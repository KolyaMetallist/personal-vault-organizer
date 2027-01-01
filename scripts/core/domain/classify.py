"""Pure classification logic mapping one file to a destination or exclusion."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from scripts.core.domain import naming
from scripts.core.domain.enums import (
    ClassificationSource,
    MediaClass,
    SecurityFlag,
    strictest_security_flag,
)

FALLBACK_TARGET_REL_PATH = "99_QUARANTINE_AND_REVIEW"


def _match_any_pattern(patterns: list[str], text: str) -> bool:
    """Return True if any regex matches `text` case-insensitively."""
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)


@dataclass
class ClassificationOutcome:
    """Result of classifying a single file against rules and media heuristics."""

    media_class: str
    target_rel_path: str | None
    target_file_name: str
    security_flag: str
    classification_source: str
    confidence: float
    override_learned_route: bool = False


def is_system_junk(file_name: str, source_path: str, media_filter: dict) -> bool:
    """Check whether a file is system or editor junk per `media_filter.yaml`.

    Args:
        file_name: Base name of the file.
        source_path: Full source path, matched against path patterns.
        media_filter: Loaded media filter configuration.

    Returns:
        True if the file matches a junk name, name pattern, or path pattern.
    """
    return (
        file_name in media_filter.get("system_junk_filenames", [])
        or _match_any_pattern(media_filter.get("system_junk_filename_patterns", []), file_name)
        or _match_any_pattern(media_filter.get("system_junk_path_patterns", []), source_path)
    )


def classify_file(
    source_path: str,
    file_name: str,
    rules: dict,
    media_filter: dict,
    preserve_name: bool = False,
    created_at_orig: str | None = None,
) -> ClassificationOutcome:
    """Classify one file using `rules.yaml` and `media_filter.yaml` heuristics.

    Pure function: no I/O, no database access.

    Args:
        source_path: Absolute source path, matched against regex patterns.
        file_name: Base file name, also matched against patterns.
        rules: Parsed `config/rules.yaml` document.
        media_filter: Parsed `config/media_filter.yaml` document.
        preserve_name: True when the row's name must survive verbatim.
        created_at_orig: ISO 8601 creation timestamp used as naming fallback date.

    Returns:
        The resulting `ClassificationOutcome`.

    Raises:
        ValueError: If a matched rule sets a non-boolean `override_learned_route`.
    """
    security_flag = SecurityFlag.NORMAL.value
    if _match_any_pattern(rules.get("never_sync_to_onedrive", []), source_path):
        security_flag = SecurityFlag.NEVER_SYNC_TO_ONEDRIVE.value
    if _match_any_pattern(rules.get("never_send_to_llm", []), source_path):
        security_flag = SecurityFlag.NEVER_SEND_TO_LLM.value

    if is_system_junk(file_name, source_path, media_filter):
        return ClassificationOutcome(
            media_class=MediaClass.SYSTEM_JUNK.value,
            target_rel_path=None,
            target_file_name=file_name,
            security_flag=security_flag,
            classification_source=ClassificationSource.EXCLUDED_MEDIA.value,
            confidence=1.0,
        )

    keep_name = preserve_name or naming.is_signature_artifact(file_name)

    for category in rules.get("categories", []):
        if _match_any_pattern(category.get("patterns", []), source_path):
            override_learned_route = category.get("override_learned_route", False)
            if not isinstance(override_learned_route, bool):
                raise ValueError(f"Rule {category.get('id')!r} has a non-boolean override_learned_route")
            category_flag = category.get("security_flag") or SecurityFlag.NORMAL.value
            security_flag = strictest_security_flag(security_flag, category_flag)
            return ClassificationOutcome(
                media_class=category.get("media_class"),
                target_rel_path=category.get("target_rel_path"),
                target_file_name=(
                    file_name if keep_name else naming.compute_target_file_name(file_name, created_at_orig)
                ),
                security_flag=security_flag,
                classification_source=ClassificationSource.RULE.value,
                confidence=0.9,
                override_learned_route=override_learned_route,
            )

    ext = Path(file_name).suffix.lower()
    is_regular_media = ext not in media_filter.get("document_extensions", []) and (
        ext in media_filter.get("regular_media_extensions", [])
        or _match_any_pattern(media_filter.get("regular_media_filename_patterns", []), file_name)
        or any(d in source_path for d in media_filter.get("regular_media_source_dirs", []))
    )
    if is_regular_media:
        keep_exceptions = media_filter.get("keep_exceptions", {})
        is_kept = _match_any_pattern(
            keep_exceptions.get("path_patterns", []), source_path
        ) or _match_any_pattern(keep_exceptions.get("filename_patterns", []), file_name)
        if not is_kept:
            return ClassificationOutcome(
                media_class=MediaClass.REGULAR_MEDIA.value,
                target_rel_path=None,
                target_file_name=file_name,
                security_flag=security_flag,
                classification_source=ClassificationSource.EXCLUDED_MEDIA.value,
                confidence=0.6,
            )

    return ClassificationOutcome(
        media_class=MediaClass.DOCUMENT.value,
        target_rel_path=FALLBACK_TARGET_REL_PATH,
        target_file_name=file_name if keep_name else naming.fit_to_budget(file_name),
        security_flag=security_flag,
        classification_source=ClassificationSource.NEEDS_LLM.value,
        confidence=0.0,
    )
