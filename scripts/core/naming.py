"""Deterministic, bundle-safe filename normalization for `vault plan`.

`compute_target_file_name` derives `YYYY-MM-DD__Category__ShortDescription.ext`
for an ordinary, rule-matched document, per the original architecture spec
(`architecture_and_taxonomy.ru.md`/`.en.md`, section 3). Extracting a date from
a document's own content ("date from text" in that spec) is deliberately out
of scope: it would require OCR/content reads for every file passed through
`plan.classify_file`, which is meant to stay a fast, pure, dependency-light
function - and risks leaking a `never_send_to_llm` file's content into a date
string. The date priority implemented here is therefore: a date embedded in
the original file name, else the recorded `created_at_orig` (birthtime,
already falling back to `mtime` at scan time - see `common.get_orig_dates`).

Callers must not use this for a file belonging to a cryptographically signed
bundle: per the File Bundling hard rule, those keep `target_file_name` equal
to the original `file_name`, unconditionally.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import date, datetime
from pathlib import Path

_CATEGORY_PREFIX_RE = re.compile(r"^\d+_")
_UNSAFE_CHARS_RE = re.compile(r"[^\w\-]+", re.UNICODE)
_REPEATED_UNDERSCORES_RE = re.compile(r"_+")
_DESCRIPTION_MAX_LENGTH = 60
_UNKNOWN_DATE = "0000-00-00"

# Only unambiguous, separator-delimited or fixed-width forms - never a bare
# day/month guess - and only accepted once `date()` confirms the numbers form
# a real calendar date, so an 8-digit serial number or order id is rejected
# rather than silently mislabeled.
_FILENAME_DATE_PATTERNS = (
    re.compile(r"(?<!\d)(?P<y>(?:19|20)\d{2})-(?P<m>\d{2})-(?P<d>\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(?P<y>(?:19|20)\d{2})_(?P<m>\d{2})_(?P<d>\d{2})(?!\d)"),
    re.compile(r"(?<!\d)(?P<y>(?:19|20)\d{2})(?P<m>\d{2})(?P<d>\d{2})(?!\d)"),
)


def _category_from_target_rel_path(target_rel_path: str) -> str:
    """Derive a human-readable category label from a target folder path.

    Args:
        target_rel_path: Destination directory relative to the vault root,
            e.g. `01_IDENTITY_AND_PERSONAL/01_Passports_UA/2ndPass`.

    Returns:
        The folder's last path segment with any leading `NN_` numeric prefix
        stripped, e.g. `2ndPass`.
    """
    return _CATEGORY_PREFIX_RE.sub("", Path(target_rel_path).name)


def _date_from_file_name(stem: str) -> tuple[date, str] | None:
    """Look for an unambiguous calendar date embedded in a file name.

    Args:
        stem: File name without its extension.

    Returns:
        A `(parsed_date, remaining_stem)` tuple, with the matched date text
        removed from `stem`, or None if no valid date was found.
    """
    for pattern in _FILENAME_DATE_PATTERNS:
        match = pattern.search(stem)
        if match is None:
            continue
        try:
            parsed = date(int(match.group("y")), int(match.group("m")), int(match.group("d")))
        except ValueError:
            continue
        return parsed, stem[: match.start()] + stem[match.end() :]
    return None


def _sanitize_description(text: str) -> str:
    """Turn arbitrary file-name text into a safe, bounded filename segment.

    Args:
        text: Free-form text, typically a file name stem with any detected
            date already removed.

    Returns:
        Text with path-unsafe/whitespace runs collapsed to a single `_`,
        leading/trailing `_` stripped, and truncated to
        `_DESCRIPTION_MAX_LENGTH` characters. Empty input yields `"file"`.
    """
    # NFC first: macOS commonly reports accented/Cyrillic file names decomposed
    # (base letter + combining mark, e.g. "й" as "и" + U+0306). `\w` does not
    # match a lone combining mark, so without this a scanned "й"/"ї" would
    # silently lose its mark instead of surviving as one precomposed letter.
    normalized = unicodedata.normalize("NFC", text)
    collapsed = _REPEATED_UNDERSCORES_RE.sub("_", _UNSAFE_CHARS_RE.sub("_", normalized)).strip("_")
    return collapsed[:_DESCRIPTION_MAX_LENGTH] or "file"


def compute_target_file_name(file_name: str, target_rel_path: str, created_at_orig: str | None) -> str:
    """Compute the normalized `YYYY-MM-DD__Category__ShortDescription.ext` name.

    Args:
        file_name: Original base file name, including extension.
        target_rel_path: Destination directory the file was routed to; its
            last path segment becomes the `Category` slot.
        created_at_orig: ISO 8601 creation timestamp recorded at scan time, or
            None if unavailable.

    Returns:
        The normalized file name, with the original extension preserved.
    """
    stem = Path(file_name).stem
    ext = Path(file_name).suffix

    found = _date_from_file_name(stem)
    if found is not None:
        parsed_date, remaining_stem = found
    else:
        parsed_date = datetime.fromisoformat(created_at_orig).date() if created_at_orig else None
        remaining_stem = stem

    date_prefix = parsed_date.isoformat() if parsed_date is not None else _UNKNOWN_DATE
    category = _category_from_target_rel_path(target_rel_path)
    description = _sanitize_description(remaining_stem)
    return f"{date_prefix}__{category}__{description}{ext}"
