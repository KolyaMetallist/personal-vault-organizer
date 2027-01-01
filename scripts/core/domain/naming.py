"""Deterministic, bundle-safe filename normalization for `vault plan`.

`compute_target_file_name` derives `YYYY-MM-DD_ShortDescription.ext` for an
ordinary, rule-matched document. The category is not repeated inside the name:
the destination folder already carries it.

Callers must not use this for a file belonging to a cryptographically signed
bundle: per the File Bundling hard rule, those keep `target_file_name` equal to
the original `file_name`, unconditionally. `is_signature_artifact` re-checks
that from the file name alone.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date, datetime
from pathlib import Path

_UNSAFE_CHARS_RE = re.compile(r"[^\w\-]+", re.UNICODE)
_REPEATED_UNDERSCORES_RE = re.compile(r"_+")

# 130 bytes, not the 255 macOS/rclone allow: an eCryptfs-encrypted share on a
# Synology NAS caps a file name at 143 bytes; margin leaves room for suffixes.
NAME_MAX_CHARS = 80
NAME_MAX_BYTES = 130

_TAIL_KEEP = 24
_SHORTEN_JOINER = "__"
_MIN_PLAUSIBLE_YEAR = 1995

SIGNATURE_SUFFIXES = frozenset({".p7s", ".asice"})
_OPAQUE_NAME = re.compile(
    r"(?i)^(?:\d[\d_. -]*|"
    r"(?:img|dsc|pxl|file|scan(?:ner)?|photo|image|pic|untitled|document|"
    r"screen[ _-]?shot|скан|фото|документ|заява|заявление|шаблон|template|"
    r"довідка|довидка|dovidka|справка)[\W_\d]*"
    r"(?:(?:scan|скан)[\W_\d]*)?(?:(?:signed|copy|копия|compressed|small)[\W_\d]*)?)$"
)

_FILENAME_DATE_PATTERNS = (
    re.compile(r"(?<!\d)(?P<y>(?:19|20)\d{2})[-_.](?P<m>\d{2})[-_.](?P<d>\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(?P<d>\d{2})[-_.](?P<m>\d{2})[-_.](?P<y>(?:19|20)\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(?P<y>(?:19|20)\d{2})(?P<m>\d{2})(?P<d>\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(?P<d>\d{2})(?P<m>\d{2})(?P<y>(?:19|20)\d{2})(?!\d)"),
)


def is_signature_artifact(file_name: str) -> bool:
    """Check whether a file name carries a cryptographic-signature suffix.

    Tests every dot-separated segment, not just the last one, so compound
    names like `report.pdf.asice.zip` or `filing.docx.p7s.signs.pdf` remain
    protected.

    Args:
        file_name: Original base file name, including extension.

    Returns:
        True if any extension segment is a signature suffix.
    """
    return any(suffix.lower() in SIGNATURE_SUFFIXES for suffix in Path(file_name).suffixes)


def needs_content_review(file_name: str) -> bool:
    """Flag opaque names for local review without guessing their contents.

    Args:
        file_name: File name including its extension.

    Returns:
        True when the description contains only generic labels and numbers.
    """
    path = Path(file_name)
    if is_signature_artifact(file_name):
        while path.suffix:
            path = path.with_suffix("")
        stem = path.name
    else:
        stem = path.stem
    stem = unicodedata.normalize("NFC", stem)
    stem = re.sub(r"^\d{4}-\d{2}-\d{2}_", "", stem)
    return bool(_OPAQUE_NAME.fullmatch(stem))


def _date_from_file_name(stem: str) -> tuple[date, str] | None:
    """Extract an unambiguous calendar date from a file name stem."""
    for pattern in _FILENAME_DATE_PATTERNS:
        for match in pattern.finditer(stem):
            try:
                parsed = date(int(match.group("y")), int(match.group("m")), int(match.group("d")))
            except ValueError:
                continue
            return parsed, stem[: match.start()] + stem[match.end() :]
    return None


def _date_from_metadata(created_at_orig: str | None) -> date | None:
    """Parse a recorded birthtime/mtime, rejecting implausibly old values."""
    if not created_at_orig:
        return None
    try:
        parsed = datetime.fromisoformat(created_at_orig).date()
    except ValueError:
        return None
    return parsed if parsed.year >= _MIN_PLAUSIBLE_YEAR else None


def _clip(text: str, max_chars: int, max_bytes: int) -> str:
    """Cut `text` from the end until it fits both character and byte limits."""
    clipped = text[: max(max_chars, 0)]
    while clipped and len(clipped.encode("utf-8")) > max_bytes:
        clipped = clipped[:-1]
    return clipped


def _shorten(text: str, max_chars: int, max_bytes: int) -> str:
    """Shorten `text` from the middle, keeping its head and its tail."""
    if len(text) <= max_chars and len(text.encode("utf-8")) <= max_bytes:
        return text
    tail = _clip(text[-_TAIL_KEEP:], max_chars, max_bytes)
    head_chars = max_chars - len(tail) - len(_SHORTEN_JOINER)
    head_bytes = max_bytes - len(tail.encode("utf-8")) - len(_SHORTEN_JOINER)
    head = _clip(text, head_chars, head_bytes)
    return f"{head}{_SHORTEN_JOINER}{tail}" if head else tail


def _sanitize_description(text: str) -> str:
    """Normalize to NFC and replace unsafe/whitespace runs with single `_`."""
    normalized = unicodedata.normalize("NFC", text)
    return _REPEATED_UNDERSCORES_RE.sub("_", _UNSAFE_CHARS_RE.sub("_", normalized)).strip("_")


def fit_to_budget(file_name: str) -> str:
    """Shorten a name that is kept as-is without otherwise rewriting it.

    Args:
        file_name: Original base file name, including extension.

    Returns:
        `file_name` unchanged when it fits, otherwise shortened from the middle.
    """
    ext = Path(file_name).suffix
    stem = file_name[: len(file_name) - len(ext)] if ext else file_name
    fitted = _shorten(
        stem,
        NAME_MAX_CHARS - len(ext),
        NAME_MAX_BYTES - len(ext.encode("utf-8")),
    )
    return f"{fitted}{ext}"


def compute_target_file_name(file_name: str, created_at_orig: str | None) -> str:
    """Compute the normalized `YYYY-MM-DD_ShortDescription.ext` name.

    Args:
        file_name: Original base file name, including extension.
        created_at_orig: ISO 8601 creation timestamp recorded at scan time, or None.

    Returns:
        Normalized file name within `NAME_MAX_CHARS` and `NAME_MAX_BYTES`.
    """
    stem = Path(file_name).stem
    ext = Path(file_name).suffix

    found = _date_from_file_name(stem)
    if found is not None:
        parsed_date, remaining_stem = found
    else:
        parsed_date, remaining_stem = _date_from_metadata(created_at_orig), stem

    prefix = f"{parsed_date.isoformat()}_" if parsed_date is not None else ""
    description = _shorten(
        _sanitize_description(remaining_stem),
        NAME_MAX_CHARS - len(prefix) - len(ext),
        NAME_MAX_BYTES - len(prefix.encode("utf-8")) - len(ext.encode("utf-8")),
    )

    if not description:
        return f"{parsed_date.isoformat()}{ext}" if parsed_date is not None else f"file{ext}"
    return f"{prefix}{description}{ext}"


def disambiguate(file_name: str, taken: set[str], seed: str) -> str:
    """Make `file_name` unique within one target folder, deterministically.

    Args:
        file_name: Normalized name produced by `compute_target_file_name`.
        taken: Names already claimed in the same target folder.
        seed: Stable per-file value to derive the suffix from (typically source path).

    Returns:
        `file_name` if free, otherwise disambiguated with a short SHA-256 digest of `seed`.
    """
    if file_name not in taken:
        return file_name

    ext = Path(file_name).suffix
    base = file_name[: len(file_name) - len(ext)] if ext else file_name
    digest = hashlib.sha256(seed.encode("utf-8")).hexdigest()

    for width in (4, 8, 16, 64):
        marker = f"{_SHORTEN_JOINER}{digest[:width]}"
        head = _shorten(
            base,
            NAME_MAX_CHARS - len(marker) - len(ext),
            NAME_MAX_BYTES - len(marker) - len(ext.encode("utf-8")),
        )
        candidate = f"{head}{marker}{ext}"
        if candidate not in taken:
            return candidate
    return f"{base}{_SHORTEN_JOINER}{digest}{ext}"
