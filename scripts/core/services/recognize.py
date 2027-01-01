"""Layered document recognition for `vault content-review --recognize`."""

from __future__ import annotations

import base64
import io
import json
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from scripts.core.domain.enums import FileStatus, SecurityFlag
from scripts.core.domain.schemas import PassportFileEntry, RecognitionConfig
from scripts.core.infra import common, db, fs_safe
from scripts.core.infra.ai import ai_provider, dial_api
from scripts.core.services import passport_review

_VISION_HELPER = Path(__file__).resolve().parent.parent / "vision_ocr.swift"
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
_DEFAULTS = RecognitionConfig().model_dump()
_RAPIDOCR_LOCK = threading.Lock()
_RAPIDOCR_ENGINE: Any = None
_RAPIDOCR_FAILED = False


class RecognitionError(Exception):
    """Raised when a review input or AI provider cannot be used safely."""


def _best_effort(fn: Callable[[], Any], default: Any) -> Any:
    """Run an optional parser/OCR step, returning `default` on failure."""
    try:
        return fn()
    except Exception:  # noqa: BLE001 - optional extractors must not abort a folder review
        return default


def settings(config: common.VaultConfigInput) -> dict[str, Any]:
    """Merge `recognition` overrides from the config with defaults.

    Args:
        config: Loaded `VaultConfig` or configuration mapping.

    Returns:
        Effective recognition settings.
    """
    overrides = common.ensure_config_dict(config).get("recognition")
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
            path.is_dir()
            and not path.is_symlink()
            and len(relative.parts) <= max_depth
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
    """Detect MIME type from magic bytes when `filetype` is installed."""
    try:
        import filetype
    except ImportError:
        return None
    guess = _best_effort(lambda: filetype.guess(str(path)), None)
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


def _pdf_text(path: Path, meta: dict[str, Any]) -> str:
    """Extract embedded text and metadata from the first 20 PDF pages."""
    import pymupdf

    with pymupdf.open(path) as document:
        meta["total_pages"] = len(document)
        info = document.metadata or {}
        for src_key, dst_key in (("title", "doc_title"), ("author", "doc_author")):
            val = (info.get(src_key) or "").strip()
            if val:
                meta[dst_key] = val[:200]
        return "\n".join(page.get_text() for page in list(document)[:20])


def _textutil_text(path: Path) -> str:
    """Convert an Office/rich-text file to plain text via macOS `textutil`."""
    result = subprocess.run(
        ["textutil", "-convert", "txt", "-stdout", str(path)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return result.stdout if result.returncode == 0 else ""


def _xlsx_text(path: Path) -> str:
    """Extract cell values from an `.xlsx` workbook via `openpyxl`."""
    import openpyxl

    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    return "\n".join(
        " ".join(str(cell) for cell in row if cell is not None)
        for sheet in workbook.worksheets
        for row in sheet.iter_rows(values_only=True)
    )


def _xls_text(path: Path) -> str:
    """Extract cell values from a legacy `.xls` workbook via `xlrd`."""
    import xlrd

    book = xlrd.open_workbook(str(path))
    return "\n".join(
        " ".join(str(value) for value in sheet.row_values(index) if value != "")
        for sheet in book.sheets()
        for index in range(sheet.nrows)
    )


def _extract_by_extension(path: Path, ext: str) -> str:
    """Dispatch non-PDF text extraction by lowercased file extension."""
    match ext:
        case ".docx":
            try:
                return _docx_text(path)
            except ImportError:
                return _textutil_text(path)
        case ".pptx":
            try:
                return _pptx_text(path)
            except ImportError:
                return ""
        case ".xlsx":
            return _xlsx_text(path)
        case ".xls":
            return _xls_text(path)
        case _ if ext in _OFFICE_EXTENSIONS:
            return _textutil_text(path)
        case _ if ext in _PLAIN_EXTENSIONS:
            return path.read_text(encoding="utf-8", errors="replace")
        case _:
            return ""


def _text_layer(path: Path, mime: str | None = None) -> tuple[str, dict[str, Any]]:
    """Read embedded text and document metadata without OCR."""
    meta: dict[str, Any] = {}
    if _is_pdf(path, mime):
        text = _best_effort(lambda: _pdf_text(path, meta), "")
        return text, meta
    ext = path.suffix.lower()
    text = _best_effort(lambda: _extract_by_extension(path, ext), "")
    return text, meta


def _render_images(path: Path, max_pages: int = _MAX_PAGES, mime: str | None = None) -> list[Any]:
    """Render first pages of a PDF or open an image as upright RGB Pillow images."""
    pil = _pil()
    if pil is None:
        return []
    image_module, image_ops = pil

    def _render() -> list[Any]:
        rendered = []
        if _is_pdf(path, mime):
            import pymupdf

            with pymupdf.open(path) as document:
                for page in list(document)[:max_pages]:
                    pixmap = page.get_pixmap(dpi=150)
                    rendered.append(image_module.frombytes("RGB", (pixmap.width, pixmap.height), pixmap.samples))
        elif _is_image(path, mime):
            with image_module.open(path) as image:
                rendered.append(image_ops.exif_transpose(image).convert("RGB"))
        return rendered

    images = _best_effort(_render, [])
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
                "exiftool",
                "-j",
                "-n",
                "-DateTimeOriginal",
                "-CreateDate",
                "-MediaCreateDate",
                "-GPSLatitude",
                "-GPSLongitude",
                "-Duration",
                "-Title",
                "-Author",
                "-Subject",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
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

    def _read() -> dict[str, Any]:
        with path.open("rb") as handle:
            tags = exifread.process_file(handle, details=False, stop_tag="DateTimeOriginal")
        raw = str(tags.get("EXIF DateTimeOriginal") or tags.get("Image DateTime") or "")
        if re.match(r"\d{4}:\d{2}:\d{2}", raw):
            return {"date": raw[:10].replace(":", "-")}
        return {}

    return _best_effort(_read, {})


def _exif(path: Path, mime: str | None = None) -> dict[str, Any]:
    """Read capture date, GPS position, and document metadata."""
    result: dict[str, Any] = {}
    pil = _pil()
    if pil is not None and _is_image(path, mime):
        image_module, _ = pil

        def _read_pil_exif() -> dict[str, Any]:
            found: dict[str, Any] = {}
            with image_module.open(path) as image:
                exif = image.getexif()
                stamp = exif.get_ifd(0x8769).get(0x9003) or exif.get(0x0132)
                if isinstance(stamp, str) and re.match(r"\d{4}:\d{2}:\d{2}", stamp):
                    found["date"] = stamp[:10].replace(":", "-")
                gps = exif.get_ifd(0x8825)
                if gps.get(2) and gps.get(4):

                    def degrees(values: Any, ref: str) -> float:
                        value = float(values[0]) + float(values[1]) / 60 + float(values[2]) / 3600
                        return round(-value if ref in ("S", "W") else value, 5)

                    found["gps"] = [degrees(gps[2], gps.get(1, "N")), degrees(gps[4], gps.get(3, "E"))]
            return found

        result.update(_best_effort(_read_pil_exif, {}))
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
    return _best_effort(lambda: str(imagehash.dhash(images[0])), None)


def _hash_distance(left: str, right: str) -> int:
    """Return Hamming distance between two equal-length hex hashes."""
    return (int(left, 16) ^ int(right, 16)).bit_count()


def _barcodes(images: list[Any]) -> list[str]:
    """Decode QR codes and barcodes using `zxing-cpp` then `pyzbar`."""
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
            for item in _best_effort(lambda img=image: zxingcpp.read_barcodes(img), ()):
                if item.text:
                    add(item.text)
    try:
        from pyzbar import pyzbar
    except (ImportError, OSError):
        return found
    for image in images:
        for item in _best_effort(lambda img=image: pyzbar.decode(img), ()):
            add(item.data.decode("utf-8", errors="replace"))
    return found


def _mrz(text: str) -> dict[str, Any] | None:
    """Find and validate a machine-readable zone in OCR text."""
    lines = [re.sub(r"\s", "", line).upper().replace("«", "<") for line in text.splitlines()]
    lines = [line for line in lines if re.fullmatch(r"[A-Z0-9<]{28,46}", line) and "<" in line]
    for size, width, checker_name in ((2, 44, "TD3CodeChecker"), (3, 30, "TD1CodeChecker")):
        for index in range(len(lines) - size + 1):
            block = [line[:width].ljust(width, "<") for line in lines[index : index + size]]

            def _check(blk: list[str] = block, sz: int = size, cname: str = checker_name) -> dict[str, Any]:
                from mrz.checker import td1, td3

                checker = getattr(td3 if sz == 2 else td1, cname)("\n".join(blk))
                fields = checker.fields()
                return {
                    "valid": bool(checker),
                    "document_type": fields.document_type,
                    "country": fields.country,
                    "surname": fields.surname,
                    "name": fields.name,
                    "expiry_date": fields.expiry_date,
                }

            parsed = _best_effort(_check, None)
            if parsed is not None:
                return parsed
    return None


def _preprocess_for_ocr(image: Any) -> Any | None:
    """Enhance low-contrast scans with OpenCV grayscale, CLAHE, and Otsu thresholding."""
    try:
        import cv2
        import numpy as np
        from PIL import Image
    except ImportError:
        return None

    def _enhance() -> Any:
        array = np.array(image.convert("RGB"))
        gray = cv2.cvtColor(array, cv2.COLOR_RGB2GRAY)
        clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8))
        enhanced = clahe.apply(gray)
        _, thresholded = cv2.threshold(enhanced, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return Image.fromarray(thresholded)

    return _best_effort(_enhance, None)


def _autorotate_tesseract(image: Any) -> Any:
    """Rotate an image according to Tesseract OSD when orientation confidence is clear."""
    try:
        import pytesseract
    except ImportError:
        return image

    def _rotate() -> Any:
        osd = pytesseract.image_to_osd(image, output_type=pytesseract.Output.DICT)
        angle = int(osd.get("rotate", 0))
        conf = float(osd.get("orientation_conf", 0.0))
        if angle in (90, 180, 270) and conf >= 3.0:
            return image.rotate(-angle, expand=True)
        return image

    return _best_effort(_rotate, image)


def _tesseract(images: list[Any], langs: str, *, preprocess: bool = False) -> tuple[str, float]:
    """Run Tesseract OCR, optionally with OSD rotation and OpenCV preprocessing."""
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
        data = _best_effort(
            lambda img=candidate: pytesseract.image_to_data(img, lang=langs, output_type=pytesseract.Output.DICT),
            None,
        )
        if data is None:
            return "", 0.0
        words = [(word, float(conf)) for word, conf in zip(data["text"], data["conf"], strict=False) if word.strip()]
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

        def _create() -> Any:
            from rapidocr import LangRec, OCRVersion, RapidOCR
            from rapidocr.utils.typings import ModelType

            return RapidOCR(
                params={
                    "Rec.lang_type": LangRec.CYRILLIC,
                    "Rec.ocr_version": OCRVersion.PPOCRV5,
                    "Rec.model_type": ModelType.MOBILE,
                }
            )

        engine = _best_effort(_create, None)
        if engine is None:
            _RAPIDOCR_FAILED = True
            return None
        _RAPIDOCR_ENGINE = engine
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
        result = _best_effort(lambda img=image: engine(np.array(img.convert("RGB"))), None)
        if result is None:
            continue
        txts = getattr(result, "txts", None) or []
        confs = getattr(result, "scores", None) or []
        texts.extend(str(item) for item in txts if str(item).strip())
        scores.extend(float(score) * 100.0 for score in confs if isinstance(score, (int, float)))
    return "\n".join(texts), (sum(scores) / len(scores) if scores else 0.0)


def _ocr_score(text: str, confidence: float) -> float:
    """Rank OCR candidates by readable character count weighted by confidence."""
    return _text_quality(text) * (0.5 + max(0.0, min(confidence, 100.0)) / 200.0)


def _vision(images: list[Any]) -> tuple[str, float]:
    """Run Apple Vision OCR through the bundled Swift helper."""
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


def _run_ocr_pipeline(images: list[Any], options: dict[str, Any]) -> tuple[str, float, str]:
    """Run ordered OCR stages until quality thresholds are met, keeping the best result."""
    langs = options["tesseract_langs"]
    stages: list[tuple[str, Callable[[], tuple[str, float]]]] = [
        ("tesseract", lambda: _tesseract(images, langs, preprocess=False)),
        ("tesseract_preprocessed", lambda: _tesseract(images, langs, preprocess=True)),
        ("apple_vision", lambda: _vision(images)),
    ]
    if options.get("use_rapidocr"):
        stages.append(("rapidocr", lambda: _rapidocr(images)))

    best_text, best_conf, best_method, best_score = "", 0.0, "tesseract", -1.0
    for stage_name, runner in stages:
        cand_text, cand_conf = runner()
        cand_score = _ocr_score(cand_text, cand_conf)
        if cand_score > best_score:
            best_text, best_conf, best_method, best_score = cand_text, cand_conf, stage_name, cand_score
        if best_conf >= _GOOD_OCR_CONFIDENCE and _text_quality(best_text) >= _GOOD_TEXT_CHARS:
            break
    return best_text, best_conf, best_method


def extract_local(path: Path, config: common.VaultConfigInput) -> tuple[dict[str, Any], list[Any]]:
    """Run every useful local step for one file, cheapest first.

    Args:
        path: File to analyze.
        config: Loaded vault configuration.

    Returns:
        The local result dict and rendered page images.
    """
    options = settings(config)
    mime = _detect_mime(path)
    text, doc_meta = _text_layer(path, mime=mime)
    method = "text_layer" if _text_quality(text) >= _GOOD_TEXT_CHARS else None
    images = _render_images(path, mime=mime)
    confidence = 100.0 if method else 0.0
    if method is None and images:
        ocr_text, confidence, method = _run_ocr_pipeline(images, options)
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
    config: common.VaultConfigInput, relative_path: str, local: dict[str, Any], images: list[Any], folders: list[str]
) -> dict[str, Any]:
    """Classify one document using the configured AI vision provider.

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
    root: Path, items: list[tuple[Path, bool]], config: common.VaultConfigInput, *, use_dial: bool
) -> list[dict[str, Any]]:
    """Recognize files locally and, where allowed, with the configured AI provider.

    Args:
        root: Vault root.
        items: Files with a boolean indicating whether AI calls are allowed.
        config: Loaded vault configuration.
        use_dial: Whether to call the AI provider at all.

    Returns:
        One result dict per input item, in input order.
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
            results[index]["dial_skipped"] = SecurityFlag.NEVER_SEND_TO_LLM.value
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
                (
                    rep_idx
                    for rep_idx, rep_hash in representatives
                    if _hash_distance(phash, rep_hash) <= _DHASH_DUP_DISTANCE
                ),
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
        result["needs_agent_review"] = not (isinstance(confidence, (int, float)) and confidence >= threshold)
    return results


def _content_review_entries(report_path: Path) -> dict[str, PassportFileEntry]:
    """Load a private, unapplied content review with unique, in-scope file paths."""
    try:
        report = passport_review.load_review_report(report_path)
        if not report.content_review:
            raise RecognitionError("Recognition requires a content-review manifest.")
        scope = fs_safe.validate_relative_path(report.folder, label="review folder")
        entries: dict[str, PassportFileEntry] = {}
        for entry in report.entries:
            relative = fs_safe.validate_relative_path(entry.current_path, label="review file")
            if scope not in relative.parents or entry.current_path in entries or entry.error is not None:
                raise RecognitionError(f"Invalid, duplicate or out-of-scope review entry: {relative}")
            entries[entry.current_path] = entry
    except (passport_review.PassportReviewError, fs_safe.UnsafePathError) as exc:
        raise RecognitionError(str(exc)) from exc
    return entries


def _recognition_items(
    conn: sqlite3.Connection, root: Path, entries: list[PassportFileEntry]
) -> list[tuple[Path, bool]]:
    """Verify each reviewed indexed copy and compute its current AI eligibility."""
    rules = common.load_rules()
    blocked_flag = SecurityFlag.NEVER_SEND_TO_LLM.value
    blocked_patterns = [
        *rules.get(blocked_flag, []),
        *(
            pattern
            for category in rules.get("categories", [])
            if category.get("security_flag") == blocked_flag
            for pattern in category.get("patterns", [])
        ),
    ]
    destinations: dict[Path, list[db.FileRecord]] = {}
    requested = {Path(entry.current_path) for entry in entries}
    for record in db.iter_all(conn, status=FileStatus.APPLIED.value):
        if record.target_rel_path and record.target_file_name:
            destination = Path(record.target_rel_path) / record.target_file_name
            if destination in requested:
                destinations.setdefault(destination, []).append(record)

    items: list[tuple[Path, bool]] = []
    for entry in entries:
        relative = Path(entry.current_path)
        records = destinations.get(relative, [])
        if len(records) != 1 or records[0].id != entry.record_id or records[0].sha256 != entry.sha256:
            raise RecognitionError(f"Index no longer matches reviewed file: {relative}")
        record = records[0]
        try:
            path = fs_safe.resolve_regular_file_no_symlink(root, relative)
        except fs_safe.UnsafePathError as exc:
            raise RecognitionError(str(exc)) from exc
        if common.sha256_file(path) != entry.sha256:
            raise RecognitionError(f"File changed since review: {relative}")
        blocked = (
            record.security_flag == blocked_flag
            or common.match_any_pattern(blocked_patterns, record.source_path)
            or common.match_any_pattern(blocked_patterns, entry.current_path)
        )
        items.append((path, not blocked))
    return items


def run_content_recognition(
    conn: sqlite3.Connection, config: common.VaultConfigInput, report_path: Path
) -> tuple[Path, list[dict[str, Any]]]:
    """Run layered recognition for a freshly written content-review manifest.

    Enforces `never_send_to_llm` against both the index flag and `rules.yaml`
    patterns before invoking any external AI provider.

    Args:
        conn: Open vault database connection.
        config: Effective vault configuration (with any CLI override applied).
        report_path: Newly written content-review manifest JSON path.

    Returns:
        Tuple of `(recognition_report_path, results_list)`.
    """
    entries = _content_review_entries(report_path)
    root = common.get_vault_root(config)
    items = _recognition_items(conn, root, list(entries.values()))
    use_dial = dial_api.is_enabled(config)

    results = recognize_files(root, items, config, use_dial=use_dial)
    out_path = report_path.with_name(f"{report_path.stem}-recognition.json")
    payload = {"version": 1, "report": str(report_path), "use_dial": use_dial, "items": results}
    fs_safe.write_new_private_json(out_path, payload, create_parents=False)
    return out_path, results


def retry_failed(
    conn: sqlite3.Connection, config: common.VaultConfigInput, report_path: Path, payload: dict[str, Any]
) -> tuple[int, int]:
    """Re-run AI sequentially only for items whose previous call failed.

    Args:
        conn: Open vault database connection.
        config: Loaded `VaultConfig` or configuration mapping.
        report_path: Original content-review manifest.
        payload: Parsed `<report>-recognition.json`; updated in place.

    Returns:
        Tuple of `(retried_count, still_failing_count)`.

    Raises:
        RecognitionError: If any retry item is invalid, stale, or blocked by current security policy.
    """
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list) or any(not isinstance(item, dict) for item in items):
        raise RecognitionError("Invalid recognition report: expected a list of item objects.")
    failed = [(index, item.get("path")) for index, item in enumerate(items) if item.get("dial_error")]
    if not failed:
        return 0, 0
    entries = _content_review_entries(report_path)
    pending: list[PassportFileEntry] = []
    seen: set[str] = set()
    for _, relative in failed:
        if not isinstance(relative, str) or relative not in entries or relative in seen:
            raise RecognitionError("Retry item is missing from the content review or is duplicated.")
        pending.append(entries[relative])
        seen.add(relative)

    root = common.get_vault_root(config)
    paths = _recognition_items(conn, root, pending)
    for path, allowed in paths:
        if not allowed:
            raise RecognitionError(f"AI retry blocked by never_send_to_llm: {path.relative_to(root)}")

    cfg_map = common.ensure_config_dict(config)
    serial = {**cfg_map, "recognition": {**(cfg_map.get("recognition") or {}), "workers": 1}}
    for (index, _), result in zip(failed, recognize_files(root, paths, serial, use_dial=True), strict=True):
        items[index] = result
    return len(failed), sum(1 for index, _ in failed if items[index].get("dial_error"))
