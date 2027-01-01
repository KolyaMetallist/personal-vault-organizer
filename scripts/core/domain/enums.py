"""Domain enumerations shared across planning, persistence, and services."""

from __future__ import annotations

from enum import StrEnum


class SecurityFlag(StrEnum):
    """Sensitivity level governing AI classification and cloud sync."""

    NORMAL = "normal"
    NEVER_SYNC_TO_ONEDRIVE = "never_sync_to_onedrive"
    NEVER_SEND_TO_LLM = "never_send_to_llm"

    @property
    def rank(self) -> int:
        """Return monotonic strictness rank for merging security flags."""
        return _SECURITY_FLAG_RANK[self]


_SECURITY_FLAG_RANK: dict[SecurityFlag, int] = {
    SecurityFlag.NORMAL: 0,
    SecurityFlag.NEVER_SYNC_TO_ONEDRIVE: 1,
    SecurityFlag.NEVER_SEND_TO_LLM: 2,
}


def strictest_security_flag(*flags: str) -> str:
    """Return the strictest security flag value among the supplied strings.

    Args:
        *flags: Security flag strings (`normal`, `never_sync_to_onedrive`,
            `never_send_to_llm`).

    Returns:
        The highest-ranked flag as a plain string.
    """
    return max(
        (SecurityFlag(flag) for flag in flags),
        key=lambda flag: flag.rank,
    ).value


class FileStatus(StrEnum):
    """Lifecycle status of an indexed row in the `files` table."""

    SCANNED = "scanned"
    PLANNED = "planned"
    APPLIED = "applied"
    DUPLICATE = "duplicate"
    EXCLUDED_MEDIA = "excluded_media"
    INSIDE_BUNDLE = "inside_bundle"
    SUPPRESSED = "suppressed"
    SKIPPED = "skipped"


class MediaClass(StrEnum):
    """Coarse media classification assigned by `classify_file`."""

    DOCUMENT = "document"
    DIAGRAM_OR_REPAIR_PHOTO = "diagram_or_repair_photo"
    REGULAR_MEDIA = "regular_media"
    SYSTEM_JUNK = "system_junk"


class ClassificationSource(StrEnum):
    """Origin of a file record's destination folder."""

    RULE = "rule"
    EXCLUDED_MEDIA = "excluded_media"
    NEEDS_LLM = "needs_llm"
    DIAL_API = "dial_api"
    LEARNED = "learned"
    MANUAL = "manual"
    DEFAULT_QUARANTINE = "default_quarantine"
