"""Layered document recognition for `vault content-review --recognize`.

Each file goes through the cheapest useful step first:

1. Local extraction: MIME/file-type detection (for extensionless files), PDF/Office
   text layer (`pymupdf`, `python-docx`, `python-pptx`, `openpyxl`, `xlrd`, `textutil`),
   EXIF/`exifread`/`exiftool` metadata, QR codes and barcodes (`zxing-cpp`, `pyzbar`),
   MRZ checksum validation, perceptual hashing (`imagehash`), then OCR (Tesseract,
   OpenCV-preprocessed/rotated Tesseract, Apple Vision, optional RapidOCR ONNX).
2. DIAL vision (when enabled and the file is not `never_send_to_llm`): rendered pages
   plus local text/metadata are sent to classify the document and propose a folder and
   name. Visually identical photos (`dhash` distance <= 2, non-PDF, low text) reuse
   one DIAL call.
3. Anything DIAL could not resolve confidently is marked `needs_agent_review`, so an
   assistant only reads those files itself.

Optional libraries are imported lazily; a missing tool only skips its step.
"""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import subprocess
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from scripts.core import ai_provider

_VISION_HELPER = Path(__file__).with_name("vision_ocr.swift")
_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".tif", ".tiff", ".heic", ".heif", ".webp", ".bmp", ".gif"}
_OFFICE_EXTENSIONS = {".doc", ".docx", ".rtf", ".odt", ".rtfd", ".wordml", ".webarchive"}
_PLAIN_EXTENSIONS = {".txt", ".csv", ".xml", ".html", ".htm", ".json", ".md", ".eml"}
_GOOD_TEXT_CHARS = 200
_GOOD_OCR_CONFIDENCE = 70.0
_EXCERPT_CHARS = 3000
_MAX_PAGES = 2
_MAX_IMAGE_SIDE = 1600
_MAX_PAYLOAD_BYTES = 3_500_000
_DHASH_DUP_DISTANCE = 2
_RETRY_DELAYS = (3, 8, 20, 45)
_DEFAULTS = {
    "tesseract_langs": "eng+rus+ukr+bul+ron+deu+fra",
    "workers": 2,
    "agent_review_below": 0.75,
    "dial_context": "",
    "timeout_seconds": 120,
    "use_rapidocr": False,
}
_RAPIDOCR_LOCK = threading.Lock()
_RAPIDOCR_ENGINE: Any = None
_RAPIDOCR_FAILED = False


class RecognitionError(Exception):
    """Raised when DIAL cannot be configured or returns an unusable response."""


def settings(config: dict) -> dict[str, Any]:
    """Merge `recognition` overrides from the config with defaults.

    Args:
        config: Loaded vault configuration.

    Returns:
        Effective recognition settings.
    """
    overrides = config.get("recognition")
    return {**_DEFAULTS, **(overrides if isinstance(overrides, dict) else {})}


def vault_folders(root: Path, max_depth: int = 5) -> list[str]:
    """List vault folders a document may be filed into.

    Args:
        root: Vault root.
        max_depth: Maximum folder depth relative to the root.

    Returns:
        Sorted relative folder paths, excluding hidden and `_META` trees.
    """
    folders = []
    for path in root.rglob("*"):
        relative = path.relative_to(root)
        if (
            path.is_dir() and not path.is_symlink() and len(relative.parts) <= max_depth
            and not any(part.startswith((".", "_")) for part in relative.parts)
        ):
            folders.append(relative.as_posix())
    return sorted(folders)


def _text_quality(text: str) -> int:
    """Count letters and digits, a cheap proxy for how much was read."""
    return sum(char.isalnum() for char in text)


def _pil():
    """Import Pillow with HEIC support registered, or return None when unavailable."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except ImportError:
        pass
    return Image, ImageOps


def _detect_mime(path: Path) -> str | None:
    """Detect the MIME type from magic bytes when `filetype` is installed.

    Args:
        path: File to inspect.

    Returns:
        Detected MIME string, or None when unknown or unavailable.
    """
    try:
        import filetype
    except ImportError:
        return None
    try:
        guess = filetype.guess(str(path))
    except Exception:  # noqa: BLE001 - magic-byte probing is best effort
        return None
    return guess.mime if guess is not None else None


def _is_pdf(path: Path, mime: str | None) -> bool:
    """Return True when the file looks like a PDF by extension or MIME type."""
    return path.suffix.lower() == ".pdf" or mime == "application/pdf"


def _is_image(path: Path, mime: str | None) -> bool:
    """Return True when the file looks like a raster image by extension or MIME type."""
    return path.suffix.lower() in _IMAGE_EXTENSIONS or (mime is not None and mime.startswith("image/"))


def _docx_text(path: Path) -> str:
    """Extract paragraphs, tables, and headers/footers from a DOCX via `python-docx`."""
    import docx

    document = docx.Document(str(path))
    chunks: list[str] = []
    for section in document.sections:
        for part in (section.header, section.footer):
            for paragraph in part.paragraphs:
                if paragraph.text.strip():
                    chunks.append(paragraph.text.strip())
    for paragraph in document.paragraphs:
        if paragraph.text.strip():
            chunks.append(paragraph.text.strip())
    for table in document.tables:
        for row in table.rows:
            cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
            if cells:
                chunks.append(" | ".join(cells))
    return "\n".join(chunks)


def _pptx_text(path: Path) -> str:
    """Extract slide text and tables from a PPTX via `python-pptx`."""
    import pptx

    presentation = pptx.Presentation(str(path))
    chunks: list[str] = []
    for slide in presentation.slides:
        for shape in slide.shapes:
            if shape.has_text_frame and shape.text_frame.text.strip():
                chunks.append(shape.text_frame.text.strip())
            if shape.has_table:
                for row in shape.table.rows:
                    cells = [cell.text.strip() for cell in row.cells if cell.text.strip()]
                    if cells:
                        chunks.append(" | ".join(cells))
    return "\n".join(chunks)


def _text_layer(path: Path, mime: str | None = None) -> tuple[str, dict[str, Any]]:
    """Read embedded text and document metadata without OCR.

    Args:
        path: File to read.
        mime: Optional MIME type detected from magic bytes.

    Returns:
        Extracted text and optional metadata (`total_pages`, `doc_title`, `doc_author`).
    """
    ext = path.suffix.lower()
    meta: dict[str, Any] = {}
    try:
        if _is_pdf(path, mime):
            import pymupdf

            with pymupdf.open(path) as document:
                meta["total_pages"] = len(document)
                info = document.metadata or {}
                for src_key, dst_key in (("title", "doc_title"), ("author", "doc_author")):
                    val = (info.get(src_key) or "").strip()
                    if val:
                        meta[dst_key] = val[:200]
                return "\n".join(page.get_text() for page in list(document)[:20]), meta
        if ext == ".docx":
            try:
                return _docx_text(path), meta
            except ImportError:
                pass
        if ext == ".pptx":
            try:
                return _pptx_text(path), meta
            except ImportError:
                pass
        if ext in _OFFICE_EXTENSIONS:
            result = subprocess.run(
                ["textutil", "-convert", "txt", "-stdout", str(path)],
                capture_output=True, text=True, timeout=60, check=False,
            )
            return (result.stdout if result.returncode == 0 else ""), meta
        if ext == ".xlsx":
            import openpyxl

            workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
            return "\n".join(
                " ".join(str(cell) for cell in row if cell is not None)
                for sheet in workbook.worksheets for row in sheet.iter_rows(values_only=True)
            ), meta
        if ext == ".xls":
            import xlrd

            book = xlrd.open_workbook(str(path))
            return "\n".join(
                " ".join(str(value) for value in sheet.row_values(index) if value != "")
                for sheet in book.sheets() for index in range(sheet.nrows)
            ), meta
        if ext in _PLAIN_EXTENSIONS:
            return path.read_text(encoding="utf-8", errors="replace"), meta
    except Exception:  # noqa: BLE001 - one unreadable file must not stop a folder review
        return "", meta
    return "", meta


def _render_images(path: Path, max_pages: int = _MAX_PAGES, mime: str | None = None) -> list[Any]:
    """Render the first pages of a PDF or open an image as upright RGB Pillow images.

    Args:
        path: File to render.
        max_pages: Maximum number of PDF pages.
        mime: Optional MIME type detected from magic bytes.

    Returns:
        Rendered images, empty when the format or library is unavailable.
    """
    pil = _pil()
    if pil is None:
        return []
    image_module, image_ops = pil
    images = []
    try:
        if _is_pdf(path, mime):
            import pymupdf

            with pymupdf.open(path) as document:
                for page in list(document)[:max_pages]:
                    pixmap = page.get_pixmap(dpi=150)
                    images.append(image_module.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples))
        elif _is_image(path, mime):
            with image_module.open(path) as image:
                images.append(image_ops.exif_transpose(image).convert("RGB"))
    except Exception:  # noqa: BLE001 - corrupt images are reported as unreadable, not fatal
        return []
    for image in images:
        image.thumbnail((_MAX_IMAGE_SIDE, _MAX_IMAGE_SIDE))
    return images


def _exiftool_metadata(path: Path) -> dict[str, Any]:
    """Read selected metadata fields with `exiftool` when installed."""
    if shutil.which("exiftool") is None:
        return {}
    try:
        proc = subprocess.run(
            [
                "exiftool", "-j", "-n",
                "-DateTimeOriginal", "-CreateDate", "-MediaCreateDate",
                "-GPSLatitude", "-GPSLongitude", "-Duration",
                "-Title", "-Author", "-Subject",
                str(path),
            ],
            capture_output=True, text=True, timeout=15, check=False,
        )
        if proc.returncode != 0:
            return {}
        payload = json.loads(proc.stdout)
        if not isinstance(payload, list) or not payload:
            return {}
        item = payload[0]
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        return {}
    result: dict[str, Any] = {}
    for key in ("DateTimeOriginal", "CreateDate", "MediaCreateDate"):
        raw = item.get(key)
        if isinstance(raw, str) and re.match(r"\d{4}:\d{2}:\d{2}", raw):
            result["date"] = raw[:10].replace(":", "-")
            break
    lat, lon = item.get("GPSLatitude"), item.get("GPSLongitude")
    if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
        result["gps"] = [round(float(lat), 5), round(float(lon), 5)]
    if isinstance(item.get("Duration"), (int, float)):
        result["duration_seconds"] = round(float(item["Duration"]), 1)
    for src, dst in (("Title", "doc_title"), ("Author", "doc_author"), ("Subject", "doc_subject")):
        val = item.get(src)
        if isinstance(val, str) and val.strip():
            result[dst] = val.strip()[:200]
    return result


def _exifread_metadata(path: Path) -> dict[str, Any]:
    """Fallback EXIF date reader using pure-Python `exifread`."""
    try:
        import exifread
    except ImportError:
        return {}
    try:
        with path.open("rb") as handle:
            tags = exifread.process_file(handle, details=False, stop_tag="DateTimeOriginal")
        raw = str(tags.get("EXIF DateTimeOriginal") or tags.get("Image DateTime") or "")
        if re.match(r"\d{4}:\d{2}:\d{2}", raw):
            return {"date": raw[:10].replace(":", "-")}
    except Exception:  # noqa: BLE001 - metadata is optional
        return {}
    return {}


def _exif(path: Path, mime: str | None = None) -> dict[str, Any]:
    """Read capture date, GPS position, and document metadata.

    Args:
        path: File to inspect.
        mime: Optional MIME type detected from magic bytes.

    Returns:
        A mapping with optional `date`, `gps`, `duration_seconds`, and doc metadata keys.
    """
    result: dict[str, Any] = {}
    pil = _pil()
    if pil is not None and _is_image(path, mime):
        image_module, _ = pil
        try:
            with image_module.open(path) as image:
                exif = image.getexif()
                stamp = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)
                if isinstance(stamp, str) and re.match(r"\d{4}:\d{2}:\d{2}", stamp):
                    result["date"] = stamp[:10].replace(":", "-")
                gps = exif.get_ifd(0x8825)
                if gps.get(2) and gps.get(4):
                    def degrees(values: Any, ref: str) -> float:
                        value = float(values[0]) + float(values[1]) / 60 + float(values[2]) / 3600
                        return round(-value if ref in ("S", "W") else value, 5)

                    result["gps"] = [degrees(gps[2], gps.get(1, "N")), degrees(gps[4], gps.get(3, "E"))]
        except Exception:  # noqa: BLE001 - metadata is optional
            pass
    if "date" not in result and _is_image(path, mime):
        result.update(_exifread_metadata(path))
    if not {"date", "gps"}.issubset(result):
        for key, value in _exiftool_metadata(path).items():
            result.setdefault(key, value)
    return result


def _perceptual_hash(images: list[Any]) -> str | None:
    """Compute a difference hash (`dhash`) of the first rendered page."""
    if not images:
        return None
    try:
        import imagehash
    except ImportError:
        return None
    try:
        return str(imagehash.dhash(images[0]))
    except Exception:  # noqa: BLE001 - perceptual hashing is best effort
        return None


def _hash_distance(left: str, right: str) -> int:
    """Return Hamming distance between two equal-length hex hashes."""
    return (int(left, 16) ^ int(right, 16)).bit_count()


def _barcodes(images: list[Any]) -> list[str]:
    """Decode QR codes, PDF417, DataMatrix, Aztec, and linear barcodes.

    Uses `zxing-cpp` first (better on rotated or low-contrast scans), then falls
    back to `pyzbar`. Payloads are deduplicated and truncated.

    Args:
        images: Rendered pages.

    Returns:
        Unique decoded payloads.
    """
    found: list[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        cleaned = value[:300]
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            found.append(cleaned)

    try:
        import zxingcpp
    except ImportError:
        zxingcpp = None  # type: ignore[assignment]
    if zxingcpp is not None:
        for image in images:
            try:
                for item in zxingcpp.read_barcodes(image):
                    if item.text:
                        add(item.text)
            except Exception:  # noqa: BLE001 - decoding is best effort
                continue
    try:
        from pyzbar import pyzbar
    except (ImportError, OSError):
        return found
    for image in images:
        try:
            for item in pyzbar.decode(image):
                add(item.data.decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001 - decoding is best effort
            continue
    return found


def _mrz(text: str) -> dict[str, Any] | None:
    """Find and validate a machine-readable zone in OCR text.

    Args:
        text: OCR text.

    Returns:
        Selected MRZ fields with a checksum verdict, or None when no MRZ was found.
    """
    lines = [re.sub(r"\s", "", line).upper().replace("«", "<") for line in text.splitlines()]
    lines = [line for line in lines if re.fullmatch(r"[A-Z0-9<]{28,46}", line) and "<" in line]
    for size, width, checker_name in ((2, 44, "TD3CodeChecker"), (3, 30, "TD1CodeChecker")):
        for index in range(len(lines) - size + 1):
            block = [line[:width].ljust(width, "<") for line in lines[index:index + size]]
            try:
                from mrz.checker import td1, td3

                checker = getattr(td3 if size == 2 else td1, checker_name)("\n".join(block))
                fields = checker.fields()
            except Exception:  # noqa: BLE001 - malformed candidates are skipped
                continue
            return {
                "valid": bool(checker),
                "document_type": fields.document_type,
                "country": fields.country,
                "surname": fields.surname,
                "name": fields.name,
                "expiry_date": fields.expiry_date,
            }
    return None


def _preprocess_for_ocr(image: Any) -> Any | None:
    """Enhance low-contrast scans with OpenCV grayscale, CLAHE, and Otsu thresholding."""
    try:
        import cv2
        import numpy as np
        from PIL import Image
    except ImportError:
        return None
    try:
        array = np.array(image.convert("RGB"))
        gray = cv2.cvtColor(array, cv2.COLOR_RGB2GRAY)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        _, thresholded = cv2.threshold(enhanced, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return Image.fromarray(thresholded)
    except Exception:  # noqa: BLE001 - preprocessing is best effort
        return None


def _autorotate_tesseract(image: Any) -> Any:
    """Rotate an image according to Tesseract OSD when orientation confidence is clear."""
    try:
        import pytesseract
    except ImportError:
        return image
    try:
        osd = pytesseract.image_to_osd(image, output_type=pytesseract.Output.DICT)
        angle = int(osd.get("rotate", 0))
        conf = float(osd.get("orientation_conf", 0.0))
        if angle in (90, 180, 270) and conf >= 3.0:
            return image.rotate(-angle, expand=True)
    except Exception:  # noqa: BLE001 - OSD fails cleanly on photos or tiny scans
        return image
    return image


def _tesseract(images: list[Any], langs: str, *, preprocess: bool = False) -> tuple[str, float]:
    """Run Tesseract OCR, optionally with OSD rotation and OpenCV contrast enhancement.

    Args:
        images: Rendered pages.
        langs: Tesseract language list, e.g. `eng+rus`.
        preprocess: Apply orientation check and CLAHE/Otsu preprocessing before OCR.

    Returns:
        Text and mean word confidence (0-100); empty when Tesseract is unavailable.
    """
    try:
        import pytesseract
    except ImportError:
        return "", 0.0
    texts, confidences = [], []
    for image in images:
        candidate = _autorotate_tesseract(image) if preprocess else image
        if preprocess:
            enhanced = _preprocess_for_ocr(candidate)
            if enhanced is not None:
                candidate = enhanced
        try:
            data = pytesseract.image_to_data(candidate, lang=langs, output_type=pytesseract.Output.DICT)
        except Exception:  # noqa: BLE001 - missing binary or language data
            return "", 0.0
        words = [(word, float(conf)) for word, conf in zip(data["text"], data["conf"]) if word.strip()]
        texts.append(" ".join(word for word, _ in words))
        confidences.extend(conf for _, conf in words if conf >= 0)
    return "\n".join(texts), (sum(confidences) / len(confidences) if confidences else 0.0)


def _rapidocr_engine() -> Any | None:
    """Lazily initialize one shared RapidOCR PP-OCRv5 ESLAV engine."""
    global _RAPIDOCR_ENGINE, _RAPIDOCR_FAILED
    if _RAPIDOCR_FAILED:
        return None
    if _RAPIDOCR_ENGINE is not None:
        return _RAPIDOCR_ENGINE
    with _RAPIDOCR_LOCK:
        if _RAPIDOCR_ENGINE is not None:
            return _RAPIDOCR_ENGINE
        if _RAPIDOCR_FAILED:
            return None
        try:
            from rapidocr import LangRec, OCRVersion, RapidOCR
            from rapidocr.utils.typings import ModelType

            _RAPIDOCR_ENGINE = RapidOCR(
                params={
                    "Rec.lang_type": LangRec.CYRILLIC,
                    "Rec.ocr_version": OCRVersion.PPOCRV5,
                    "Rec.model_type": ModelType.MOBILE,
                }
            )
        except Exception:  # noqa: BLE001 - missing package or offline model download
            _RAPIDOCR_FAILED = True
            return None
        return _RAPIDOCR_ENGINE


def _rapidocr(images: list[Any]) -> tuple[str, float]:
    """Run RapidOCR (ONNX Runtime) as a Cyrillic/Latin fallback engine."""
    engine = _rapidocr_engine()
    if engine is None:
        return "", 0.0
    try:
        import numpy as np
    except ImportError:
        return "", 0.0
    texts: list[str] = []
    scores: list[float] = []
    for image in images:
        try:
            result = engine(np.array(image.convert("RGB")))
            txts = getattr(result, "txts", None) or []
            confs = getattr(result, "scores", None) or []
            texts.extend(str(item) for item in txts if str(item).strip())
            scores.extend(float(score) * 100.0 for score in confs if isinstance(score, (int, float)))
        except Exception:  # noqa: BLE001 - one bad page must not stop review
            continue
    return "\n".join(texts), (sum(scores) / len(scores) if scores else 0.0)


def _ocr_score(text: str, confidence: float) -> float:
    """Rank OCR candidates by readable character count weighted by confidence."""
    return _text_quality(text) * (0.5 + max(0.0, min(confidence, 100.0)) / 200.0)


def _vision(images: list[Any]) -> tuple[str, float]:
    """Run Apple Vision OCR through the bundled Swift helper.

    Args:
        images: Rendered pages.

    Returns:
        Text and mean confidence (0-100); empty when the helper is unavailable.
    """
    with tempfile.TemporaryDirectory() as tmp:
        paths = []
        for index, image in enumerate(images):
            target = Path(tmp) / f"page{index}.png"
            image.save(target)
            paths.append(str(target))
        try:
            result = subprocess.run(
                ["swift", str(_VISION_HELPER), *paths], capture_output=True, text=True, timeout=300, check=False
            )
            data = json.loads(result.stdout) if result.returncode == 0 else []
        except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
            return "", 0.0
    items = [item for item in data if not item.get("error")]
    if not items:
        return "", 0.0
    return "\n".join(item["text"] for item in items), sum(item["confidence"] for item in items) / len(items)


def extract_local(path: Path, config: dict) -> tuple[dict[str, Any], list[Any]]:
    """Run every useful local step for one file, cheapest first.

    Args:
        path: File to analyze.
        config: Loaded vault configuration.

    Returns:
        The local result and the rendered page images (reused for DIAL).
    """
    options = settings(config)
    mime = _detect_mime(path)
    text, doc_meta = _text_layer(path, mime=mime)
    method = "text_layer" if _text_quality(text) >= _GOOD_TEXT_CHARS else None
    images = _render_images(path, mime=mime)
    confidence = 100.0 if method else 0.0
    if method is None and images:
        langs = options["tesseract_langs"]
        ocr_text, confidence = _tesseract(images, langs, preprocess=False)
        method = "tesseract"
        best_score = _ocr_score(ocr_text, confidence)

        if confidence < _GOOD_OCR_CONFIDENCE or _text_quality(ocr_text) < _GOOD_TEXT_CHARS:
            prep_text, prep_conf = _tesseract(images, langs, preprocess=True)
            prep_score = _ocr_score(prep_text, prep_conf)
            if prep_score > best_score:
                ocr_text, confidence, method, best_score = prep_text, prep_conf, "tesseract_preprocessed", prep_score

        if confidence < _GOOD_OCR_CONFIDENCE or _text_quality(ocr_text) < _GOOD_TEXT_CHARS:
            vision_text, vision_conf = _vision(images)
            vision_score = _ocr_score(vision_text, vision_conf)
            if vision_score > best_score:
                ocr_text, confidence, method, best_score = vision_text, vision_conf, "apple_vision", vision_score

        if options.get("use_rapidocr") and (
            confidence < _GOOD_OCR_CONFIDENCE or _text_quality(ocr_text) < _GOOD_TEXT_CHARS
        ):
            rapid_text, rapid_conf = _rapidocr(images)
            if _ocr_score(rapid_text, rapid_conf) > best_score:
                ocr_text, confidence, method = rapid_text, rapid_conf, "rapidocr"

        if _text_quality(ocr_text) > _text_quality(text):
            text = ocr_text
    elif method is None:
        method = "text_layer" if text else "none"
    metadata = {**doc_meta, **_exif(path, mime=mime)}
    result: dict[str, Any] = {
        "method": method,
        "text_chars": _text_quality(text),
        "ocr_confidence": round(confidence, 1),
        "text_excerpt": text[:_EXCERPT_CHARS],
        "pages_rendered": len(images),
        **metadata,
    }
    if mime:
        result["mime_type"] = mime
    if phash := _perceptual_hash(images):
        result["perceptual_hash"] = phash
    if codes := _barcodes(images):
        result["barcodes"] = codes
    if mrz := _mrz(text):
        result["mrz"] = mrz
    result["good"] = result["text_chars"] >= _GOOD_TEXT_CHARS and confidence >= _GOOD_OCR_CONFIDENCE
    return result, images


def _encode_images(images: list[Any]) -> list[str]:
    """Encode pages as base64 JPEG, shrinking them to stay under the payload limit."""
    side, quality = _MAX_IMAGE_SIDE, 80
    while True:
        encoded = []
        for image in images:
            copy = image.copy()
            copy.thumbnail((side, side))
            buffer = io.BytesIO()
            copy.save(buffer, format="JPEG", quality=quality)
            encoded.append(base64.b64encode(buffer.getvalue()).decode("ascii"))
        if sum(map(len, encoded)) <= _MAX_PAYLOAD_BYTES or side <= 800:
            return encoded
        side, quality = int(side * 0.75), 70


def _parse_json_reply(content: str) -> dict[str, Any]:
    """Parse a JSON object from a chat reply that may be wrapped in a Markdown fence."""
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
    match = re.search(r"\{.*\}", cleaned, re.DOTALL)
    if not match:
        raise RecognitionError("AI provider reply did not contain a JSON object")
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError as exc:
        raise RecognitionError(f"AI provider reply was not valid JSON: {exc}") from None


def _prompt(relative_path: str, local: dict[str, Any], folders: list[str], context: str) -> str:
    """Build the classification prompt for one document."""
    fact_keys = ("date", "gps", "duration_seconds", "total_pages", "doc_title", "doc_author", "barcodes", "mrz")
    facts = {key: local[key] for key in fact_keys if key in local}
    return (
        "You classify one file from a personal document archive.\n"
        f"Archive context: {context or 'none'}\n"
        f"Existing archive folders:\n{chr(10).join(folders)}\n\n"
        f"Current path: {relative_path}\n"
        f"Local metadata: {json.dumps(facts, ensure_ascii=False)}\n"
        f"Locally extracted text (may be partial or empty):\n{local.get('text_excerpt', '')}\n\n"
        "Reply with strict JSON only:\n"
        '{"doc_type": str, "person": str, "country": str, "doc_date": "YYYY-MM-DD" or null, '
        '"summary": "one sentence in Russian", "suggested_folder": one of the listed folders, '
        '"suggested_short_name": "English_Words_With_Underscores without date or extension", '
        '"confidence": number from 0 to 1}'
    )


def ask_dial(
    config: dict, relative_path: str, local: dict[str, Any], images: list[Any], folders: list[str]
) -> dict[str, Any]:
    """Classify one document using the configured AI vision provider (DIAL or OpenAI-compatible).

    Args:
        config: Loaded vault configuration (`ai_api` or legacy `dial_api`).
        relative_path: Vault-relative path of the file.
        local: Result of `extract_local`.
        images: Rendered pages from `extract_local`.
        folders: Allowed destination folders.

    Returns:
        The parsed classification object.

    Raises:
        RecognitionError: If the provider is not configured or keeps failing.
    """
    options = settings(config)
    content: list[dict[str, Any]] = [
        {"type": "text", "text": _prompt(relative_path, local, folders, options["dial_context"])}
    ]
    content.extend(
        {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{encoded}"}}
        for encoded in _encode_images(images)
    )
    provider = ai_provider.resolve_provider(config, timeout_override=int(options["timeout_seconds"]))
    try:
        reply_text = provider.chat_completion(
            [{"role": "user", "content": content}],
            temperature=0.0,
            retry_delays=_RETRY_DELAYS,
        )
    except ai_provider.AIProviderError as exc:
        raise RecognitionError(str(exc)) from None
    return _parse_json_reply(reply_text)


def recognize_files(
    root: Path, items: list[tuple[Path, bool]], config: dict, *, use_dial: bool
) -> list[dict[str, Any]]:
    """Recognize files locally and, where allowed, with DIAL.

    Visually identical eligible images (perceptual `dhash` distance <= 4) share a
    single DIAL call to conserve tokens and latency.

    Args:
        root: Vault root.
        items: Files with a flag telling whether each may be sent to DIAL.
        config: Loaded vault configuration.
        use_dial: Whether to call DIAL at all.

    Returns:
        One result per item, in input order.
    """
    options = settings(config)
    folders = vault_folders(root)
    workers = max(1, int(options["workers"]))

    def run_local(item: tuple[Path, bool]) -> tuple[Path, bool, dict[str, Any], list[Any]]:
        path, dial_allowed = item
        local, images = extract_local(path, config)
        return path, dial_allowed, local, images

    with ThreadPoolExecutor(max_workers=workers) as pool:
        extracted = list(pool.map(run_local, items))

    results: list[dict[str, Any]] = [
        {"path": path.relative_to(root).as_posix(), "local": local, "dial": None}
        for path, _, local, _ in extracted
    ]
    representatives: list[tuple[int, str]] = []
    call_indices: list[int] = []
    reused_from: dict[int, int] = {}

    for index, (path, dial_allowed, local, images) in enumerate(extracted):
        if not use_dial:
            results[index]["dial_skipped"] = "disabled"
            continue
        if not dial_allowed:
            results[index]["dial_skipped"] = "never_send_to_llm"
            continue
        if not images and not local["text_excerpt"]:
            results[index]["dial_skipped"] = "nothing_to_send"
            continue
        phash = local.get("perceptual_hash")
        if (
            isinstance(phash, str)
            and local.get("mime_type", "") != "application/pdf"
            and path.suffix.lower() != ".pdf"
            and local.get("text_chars", 0) < 80
        ):
            match_idx = next(
                (rep_idx for rep_idx, rep_hash in representatives if _hash_distance(phash, rep_hash) <= _DHASH_DUP_DISTANCE),
                None,
            )
            if match_idx is not None:
                reused_from[index] = match_idx
                continue
            representatives.append((index, phash))
        call_indices.append(index)

    def run_dial(index: int) -> tuple[int, dict[str, Any] | None, str | None]:
        path, _, local, images = extracted[index]
        try:
            reply = ask_dial(config, path.relative_to(root).as_posix(), local, images, folders)
            return index, reply, None
        except RecognitionError as exc:
            return index, None, str(exc)

    if call_indices:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for index, reply, error in pool.map(run_dial, call_indices):
                results[index]["dial"] = reply
                if error is not None:
                    results[index]["dial_error"] = error

    for index, rep_idx in reused_from.items():
        results[index]["dial"] = results[rep_idx]["dial"]
        results[index]["dial_reused_from"] = results[rep_idx]["path"]
        if "dial_error" in results[rep_idx]:
            results[index]["dial_error"] = results[rep_idx]["dial_error"]

    threshold = options["agent_review_below"]
    for result in results:
        dial = result["dial"]
        confidence = dial.get("confidence") if isinstance(dial, dict) else None
        result["needs_agent_review"] = not (
            isinstance(confidence, (int, float)) and confidence >= threshold
        )
    return results


def retry_failed(root: Path, payload: dict[str, Any], config: dict) -> tuple[int, int]:
    """Re-run DIAL, one file at a time, only for items whose previous call failed.

    Items that failed were already cleared for DIAL by the original run, so the
    `never_send_to_llm` decision is not repeated here.

    Args:
        root: Vault root.
        payload: Parsed `<report>-recognition.json`; failed items are replaced in place.
        config: Loaded vault configuration.

    Returns:
        Number of retried items and number still failing.
    """
    failed = [index for index, item in enumerate(payload.get("items", [])) if item.get("dial_error")]
    if not failed:
        return 0, 0
    serial = {**config, "recognition": {**(config.get("recognition") or {}), "workers": 1}}
    paths = [(root / payload["items"][index]["path"], True) for index in failed]
    for path, _ in paths:
        if not path.resolve().is_relative_to(root.resolve()) or not path.is_file():
            raise RecognitionError(f"Recognition item is not a vault file: {path}")
    for index, result in zip(failed, recognize_files(root, paths, serial, use_dial=True)):
        payload["items"][index] = result
    return len(failed), sum(1 for index in failed if payload["items"][index].get("dial_error"))
