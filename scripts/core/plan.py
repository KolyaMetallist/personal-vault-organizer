"""Classification and migration-plan construction.

`classify_file` is a pure function that maps one source file to a destination
folder (or to exclusion) using `rules.yaml` and `media_filter.yaml`. A
rule-matched document also gets a normalized `target_file_name` from
`scripts.core.naming`, unless it belongs to a signed bundle - see that
module's docstring for the naming scheme and its deliberate limits.
`build_plan` wires it together with deduplication, enforces that `File
Bundling` members share one destination (folder and, where renamed, name),
and writes the `reports/` outputs consumed by `vault plan`.
"""

from __future__ import annotations

import csv
import json
import sqlite3
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from scripts.core import common, db, dial_api, naming

_FALLBACK_TARGET_REL_PATH = "99_QUARANTINE_AND_REVIEW"
_EXAMPLE_PATHS_PER_CLUSTER = 5
_MIGRATION_PLAN_HEADER = (
    "id",
    "source_id",
    "source_path",
    "target_rel_path",
    "target_file_name",
    "media_class",
    "security_flag",
    "classification_source",
    "confidence",
    "status",
)


@dataclass
class ClassificationOutcome:
    """Result of classifying a single file against rules and media heuristics.

    Attributes:
        media_class: One of `document`, `diagram_or_repair_photo`,
            `regular_media`, `system_junk`.
        target_rel_path: Destination directory relative to the vault root, or
            None when the file should not be placed in the vault at all.
        target_file_name: Destination file name. Equal to the original
            `file_name` passed to `classify_file`, except for a rule-matched
            document (`classification_source == "rule"`) that is not part of
            a signed bundle, which gets `naming.compute_target_file_name`'s
            normalized name instead.
        security_flag: One of `normal`, `never_send_to_llm`,
            `never_sync_to_onedrive`.
        classification_source: Where the outcome came from: `rule`,
            `excluded_media`, or `needs_llm`.
        confidence: Classifier confidence in `[0.0, 1.0]`.
    """

    media_class: str
    target_rel_path: str | None
    target_file_name: str
    security_flag: str
    classification_source: str
    confidence: float


def classify_file(
    source_path: str,
    file_name: str,
    rules: dict,
    media_filter: dict,
    is_signed_immutable: bool = False,
    created_at_orig: str | None = None,
) -> ClassificationOutcome:
    """Classify one file using `rules.yaml` and `media_filter.yaml` heuristics.

    Pure function: no I/O, no database access.

    Args:
        source_path: Absolute source path, matched against regex patterns.
        file_name: Base file name, also matched against patterns.
        rules: Parsed `config/rules.yaml` document.
        media_filter: Parsed `config/media_filter.yaml` document.
        is_signed_immutable: True if this file belongs to a cryptographically
            signed bundle. Per the File Bundling hard rule, such a file is
            never renamed: `target_file_name` stays equal to `file_name`
            regardless of which branch below matches.
        created_at_orig: ISO 8601 creation timestamp recorded at scan time,
            used as the naming fallback date for a rule-matched document.

    Returns:
        The resulting `ClassificationOutcome`.
    """
    security_flag = "normal"
    if common.match_any_pattern(rules.get("never_sync_to_onedrive", []), source_path):
        security_flag = "never_sync_to_onedrive"
    if common.match_any_pattern(rules.get("never_send_to_llm", []), source_path):
        security_flag = "never_send_to_llm"

    if file_name in media_filter.get("system_junk_filenames", []):
        return ClassificationOutcome(
            media_class="system_junk",
            target_rel_path=None,
            target_file_name=file_name,
            security_flag=security_flag,
            classification_source="excluded_media",
            confidence=1.0,
        )

    for category in rules.get("categories", []):
        if common.match_any_pattern(category.get("patterns", []), source_path):
            if security_flag == "normal" and category.get("security_flag"):
                security_flag = category["security_flag"]
            target_rel_path = category.get("target_rel_path")
            target_file_name = (
                file_name
                if is_signed_immutable
                else naming.compute_target_file_name(file_name, target_rel_path, created_at_orig)
            )
            return ClassificationOutcome(
                media_class=category.get("media_class"),
                target_rel_path=target_rel_path,
                target_file_name=target_file_name,
                security_flag=security_flag,
                classification_source="rule",
                confidence=0.9,
            )

    ext = Path(file_name).suffix.lower()
    is_regular_media = (
        ext in media_filter.get("regular_media_extensions", [])
        or common.match_any_pattern(media_filter.get("regular_media_filename_patterns", []), file_name)
        or any(d in source_path for d in media_filter.get("regular_media_source_dirs", []))
    )
    if is_regular_media:
        keep_exceptions = media_filter.get("keep_exceptions", {})
        is_kept = common.match_any_pattern(
            keep_exceptions.get("path_patterns", []), source_path
        ) or common.match_any_pattern(keep_exceptions.get("filename_patterns", []), file_name)
        if not is_kept:
            return ClassificationOutcome(
                media_class="regular_media",
                target_rel_path=None,
                target_file_name=file_name,
                security_flag=security_flag,
                classification_source="excluded_media",
                confidence=0.6,
            )

    return ClassificationOutcome(
        media_class="document",
        target_rel_path=_FALLBACK_TARGET_REL_PATH,
        target_file_name=file_name,
        security_flag=security_flag,
        classification_source="needs_llm",
        confidence=0.0,
    )


@dataclass
class PlanResult:
    """Summary of one `build_plan` run.

    Attributes:
        total_files: Rows in the `files` table after planning.
        duplicates: Rows with `status == "duplicate"`.
        bundles: Distinct non-null `bundle_id` groups.
        needs_llm: Rows with `classification_source == "needs_llm"`.
        excluded_media: Rows with `classification_source == "excluded_media"`.
        dial_classified: Count of `needs_llm` rows for which the DIAL batch classifier
            returned a suggestion; zero when disabled, when there were no candidates,
            or when the call failed.
        migration_plan_csv: Path to `reports/migration_plan.csv`.
        needs_llm_json: Path to `reports/needs_llm.json`.
        taxonomy_diff_yaml: Path to `reports/taxonomy_diff.yaml`.
        excluded_media_csv: Path to `reports/excluded_media_report.csv`.
    """

    total_files: int
    duplicates: int
    bundles: int
    needs_llm: int
    excluded_media: int
    dial_classified: int
    migration_plan_csv: Path
    needs_llm_json: Path
    taxonomy_diff_yaml: Path
    excluded_media_csv: Path


def _enforce_bundle_consistency(conn: sqlite3.Connection, records: list[db.FileRecord]) -> int:
    """Force every `File Bundling` member to share its lowest-id member's target folder.

    Runs even for members whose `status` is `duplicate`, so a signed bundle
    member never silently diverges from its sibling's folder. A non-immutable,
    rule-matched member's `target_file_name` embeds its category, so it is
    recomputed too whenever its `target_rel_path` is overridden here -
    otherwise the name would keep naming a folder it no longer lands in.

    Args:
        conn: Open database connection.
        records: All current file records.

    Returns:
        The number of distinct non-null bundle groups found.
    """
    bundle_groups: dict[str, list[db.FileRecord]] = defaultdict(list)
    for record in records:
        if record.bundle_id is not None:
            bundle_groups[record.bundle_id].append(record)

    for members in bundle_groups.values():
        members.sort(key=lambda member: member.id)
        canonical_target = members[0].target_rel_path
        for member in members:
            if member.target_rel_path == canonical_target:
                continue
            updates: dict[str, str | None] = {"target_rel_path": canonical_target}
            if not member.is_signed_immutable and member.classification_source == "rule":
                updates["target_file_name"] = naming.compute_target_file_name(
                    member.file_name, canonical_target, member.created_at_orig
                )
            db.update_fields(conn, member.id, **updates)
            member.target_rel_path = canonical_target
            if "target_file_name" in updates:
                member.target_file_name = updates["target_file_name"]
    return len(bundle_groups)


def _write_migration_plan_csv(records: list[db.FileRecord], path: Path) -> None:
    """Write the full migration plan, including duplicates and excluded media.

    Args:
        records: All current file records.
        path: Destination CSV path.
    """
    common.ensure_parent_dir(path)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(_MIGRATION_PLAN_HEADER)
        for record in records:
            writer.writerow(
                [
                    record.id,
                    record.source_id,
                    record.source_path,
                    record.target_rel_path,
                    record.target_file_name,
                    record.media_class,
                    record.security_flag,
                    record.classification_source,
                    record.confidence,
                    record.status,
                ]
            )


def _needs_llm_candidates(records: list[db.FileRecord]) -> list[db.FileRecord]:
    """Select the `needs_llm` rows eligible for `reports/needs_llm.json` and the DIAL call.

    This is the single shared filter: it is used both to build `reports/needs_llm.json`
    below and, in `build_plan`, to build the body of the optional DIAL batch-classification
    request, so a `never_send_to_llm` file can never reach either one.

    Args:
        records: All current file records.

    Returns:
        Records with `classification_source` equal to `needs_llm` and `security_flag`
        not equal to `never_send_to_llm`.
    """
    return [
        record
        for record in records
        if record.classification_source == "needs_llm" and record.security_flag != "never_send_to_llm"
    ]


def _write_needs_llm_json(
    candidates: list[db.FileRecord], path: Path, suggestions: dict[int, dict] | None = None
) -> None:
    """Write the `needs_llm` tail, merging in any DIAL batch-classifier suggestions.

    Args:
        candidates: Records already filtered by `_needs_llm_candidates`; not
            re-filtered here.
        path: Destination JSON path.
        suggestions: Mapping of record `id` to a DIAL suggestion dict with
            `suggested_target_rel_path`, `suggested_category`, `confidence`, and
            `rationale`. Defaults to empty when None.
    """
    if suggestions is None:
        suggestions = {}

    items = []
    for record in candidates:
        item = {"id": record.id, "source_path": record.source_path, "file_name": record.file_name}
        if record.id in suggestions:
            suggestion = suggestions[record.id]
            item.update(
                {
                    "suggested_target_rel_path": suggestion["suggested_target_rel_path"],
                    "suggested_category": suggestion["suggested_category"],
                    "confidence": suggestion["confidence"],
                    "rationale": suggestion["rationale"],
                }
            )
        items.append(item)

    common.ensure_parent_dir(path)
    with path.open("w", encoding="utf-8") as fh:
        json.dump(items, fh, indent=2)


def _write_excluded_media_csv(records: list[db.FileRecord], path: Path) -> None:
    """Write the regular-media exclusion report.

    Args:
        records: All current file records.
        path: Destination CSV path.
    """
    common.ensure_parent_dir(path)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["source_path", "file_name", "reason"])
        for record in records:
            if record.classification_source == "excluded_media":
                writer.writerow([record.source_path, record.file_name, record.media_class])


def _write_taxonomy_diff(records: list[db.FileRecord], path: Path) -> None:
    """Write a statistical taxonomy-expansion proposal for the `needs_llm` tail.

    Groups by the immediate parent source folder only; no LLM call.

    Args:
        records: All current file records.
        path: Destination YAML path.
    """
    clusters: dict[str, list[str]] = defaultdict(list)
    for record in records:
        if record.classification_source == "needs_llm":
            cluster_key = Path(record.source_path).parent.name
            clusters[cluster_key].append(record.source_path)

    proposals = [
        {
            "cluster_key": cluster_key,
            "file_count": len(source_paths),
            "example_source_paths": source_paths[:_EXAMPLE_PATHS_PER_CLUSTER],
        }
        for cluster_key, source_paths in clusters.items()
    ]
    common.dump_yaml({"proposals": proposals}, path)


def build_plan(conn: sqlite3.Connection, config: dict, rules: dict, media_filter: dict) -> PlanResult:
    """Classify every scanned file and write the migration-plan reports.

    Safe to call repeatedly: re-running it on an unchanged database recomputes
    the same classification, since `classify_file` is pure and deduplication /
    bundle enforcement are idempotent.

    Args:
        conn: Open database connection.
        config: Parsed `config.local.yaml` mapping. Read for the optional DIAL
            batch-classification step below.
        rules: Parsed `config/rules.yaml` document.
        media_filter: Parsed `config/media_filter.yaml` document.

    Returns:
        A `PlanResult` with the final counts and report paths.
    """
    from scripts.core import dedup

    dedup.mark_duplicates(conn)

    for record in list(db.iter_all(conn)):
        if record.status == "duplicate":
            continue
        outcome = classify_file(
            record.source_path,
            record.file_name,
            rules,
            media_filter,
            is_signed_immutable=record.is_signed_immutable,
            created_at_orig=record.created_at_orig,
        )
        db.update_fields(
            conn,
            record.id,
            media_class=outcome.media_class,
            target_rel_path=outcome.target_rel_path,
            target_file_name=outcome.target_file_name,
            security_flag=outcome.security_flag,
            classification_source=outcome.classification_source,
            confidence=outcome.confidence,
            status="excluded_media" if outcome.target_rel_path is None else "planned",
        )

    final_records = list(db.iter_all(conn))
    bundle_count = _enforce_bundle_consistency(conn, final_records)

    needs_llm_candidates = _needs_llm_candidates(final_records)
    dial_suggestions: dict[int, dict] = {}
    if needs_llm_candidates:
        try:
            if dial_api.is_enabled(config):
                items = [
                    {"id": record.id, "source_path": record.source_path, "file_name": record.file_name}
                    for record in needs_llm_candidates
                ]
                suggestions = dial_api.classify_needs_llm_batch(items, config)
                dial_suggestions = {suggestion["id"]: suggestion for suggestion in suggestions}
        except (dial_api.DialApiError, KeyError) as exc:
            print(f"plan: skipping DIAL batch classification: {exc}", file=sys.stderr)

    repo_root = common.get_repo_root()
    reports_dir = repo_root / "reports"
    migration_plan_csv = reports_dir / "migration_plan.csv"
    needs_llm_json = reports_dir / "needs_llm.json"
    taxonomy_diff_yaml = reports_dir / "taxonomy_diff.yaml"
    excluded_media_csv = reports_dir / "excluded_media_report.csv"

    _write_migration_plan_csv(final_records, migration_plan_csv)
    _write_needs_llm_json(needs_llm_candidates, needs_llm_json, dial_suggestions)
    _write_excluded_media_csv(final_records, excluded_media_csv)
    _write_taxonomy_diff(final_records, taxonomy_diff_yaml)

    return PlanResult(
        total_files=len(final_records),
        duplicates=sum(1 for record in final_records if record.status == "duplicate"),
        bundles=bundle_count,
        needs_llm=sum(1 for record in final_records if record.classification_source == "needs_llm"),
        excluded_media=sum(1 for record in final_records if record.classification_source == "excluded_media"),
        dial_classified=len(dial_suggestions),
        migration_plan_csv=migration_plan_csv,
        needs_llm_json=needs_llm_json,
        taxonomy_diff_yaml=taxonomy_diff_yaml,
        excluded_media_csv=excluded_media_csv,
    )


def _self_check() -> None:
    """Exercise every `classify_file` branch against small synthetic rules.

    Deliberately independent of the real `config/rules.yaml` and
    `config/media_filter.yaml`, which are authored by a different agent and
    may change independently of this module.
    """
    rules = {
        "never_send_to_llm": [r"/secrets/"],
        "never_sync_to_onedrive": [r"/bank/"],
        "categories": [
            {
                "id": "bank_docs",
                "patterns": [r"/bank/.*\.pdf$"],
                "target_rel_path": "02_FINANCE_AND_TAX/01_Bank_Statements",
                "media_class": "document",
            },
            {
                "id": "signing_keys",
                "patterns": [r"/vault_keys/"],
                "target_rel_path": "01_IDENTITY_AND_PERSONAL/04_Tax_IDs_and_Keys",
                "media_class": "document",
                "security_flag": "never_send_to_llm",
            },
        ],
    }
    media_filter = {
        "regular_media_extensions": [".heic", ".jpg", ".mov"],
        "regular_media_filename_patterns": [r"^IMG_\d+"],
        "regular_media_source_dirs": ["Downloads"],
        "keep_exceptions": {
            "path_patterns": [r"/renovation_photos/"],
            "filename_patterns": [],
        },
    }

    rule_match = classify_file(
        "/Users/x/bank/statement.pdf", "statement.pdf", rules, media_filter, created_at_orig="2023-04-15T10:00:00"
    )
    assert rule_match.classification_source == "rule"
    assert rule_match.target_rel_path == "02_FINANCE_AND_TAX/01_Bank_Statements"
    assert rule_match.security_flag == "never_sync_to_onedrive"
    assert rule_match.target_file_name == "2023-04-15__Bank_Statements__statement.pdf"

    rule_match_dated_name = classify_file(
        "/Users/x/bank/2021-01-02_old_statement.pdf", "2021-01-02_old_statement.pdf", rules, media_filter
    )
    assert rule_match_dated_name.target_file_name == "2021-01-02__Bank_Statements__old_statement.pdf"

    rule_match_bundle_member = classify_file(
        "/Users/x/bank/statement.pdf",
        "statement.pdf",
        rules,
        media_filter,
        is_signed_immutable=True,
        created_at_orig="2023-04-15T10:00:00",
    )
    assert rule_match_bundle_member.target_file_name == "statement.pdf"

    stricter_flag_wins = classify_file("/Users/x/secrets/bank/key.txt", "key.txt", rules, media_filter)
    assert stricter_flag_wins.security_flag == "never_send_to_llm"
    assert stricter_flag_wins.classification_source == "needs_llm"

    category_security_override = classify_file("/Users/x/vault_keys/sign.p12", "sign.p12", rules, media_filter)
    assert category_security_override.security_flag == "never_send_to_llm"
    assert category_security_override.classification_source == "rule"

    excluded = classify_file("/Users/x/Downloads/IMG_1234.HEIC", "IMG_1234.HEIC", rules, media_filter)
    assert excluded.classification_source == "excluded_media"
    assert excluded.target_rel_path is None
    assert excluded.media_class == "regular_media"

    kept_exception = classify_file(
        "/Users/x/LABS/renovation_photos/IMG_9999.HEIC", "IMG_9999.HEIC", rules, media_filter
    )
    assert kept_exception.classification_source == "needs_llm"
    assert kept_exception.target_rel_path == _FALLBACK_TARGET_REL_PATH

    fallback = classify_file("/Users/x/Documents/42563.pdf", "42563.pdf", rules, media_filter)
    assert fallback.classification_source == "needs_llm"
    assert fallback.confidence == 0.0
    assert fallback.target_file_name == "42563.pdf"

    print("plan.classify_file self-check passed.")


if __name__ == "__main__":
    _self_check()
