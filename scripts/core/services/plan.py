"""Classification orchestration and migration-plan construction."""

from __future__ import annotations

import csv
import json
import logging
import os
import sqlite3
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from scripts.core.domain import naming
from scripts.core.domain.classify import (
    FALLBACK_TARGET_REL_PATH,
    ClassificationOutcome,
    classify_file,
    is_system_junk,
)
from scripts.core.domain.enums import (
    ClassificationSource,
    FileStatus,
    MediaClass,
    SecurityFlag,
    strictest_security_flag,
)
from scripts.core.infra import common, db
from scripts.core.infra.ai import dial_api
from scripts.core.services import dedup

logger = logging.getLogger(__name__)

_FALLBACK_TARGET_REL_PATH = FALLBACK_TARGET_REL_PATH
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

__all__ = [
    "ClassificationOutcome",
    "PlanInvariantError",
    "PlanResult",
    "build_plan",
    "classify_file",
    "is_system_junk",
    "refresh_reports",
]


@dataclass
class PlanResult:
    """Summary of one `build_plan` run."""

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
    warnings: list[str] = field(default_factory=list)


def _enforce_bundle_consistency(conn: sqlite3.Connection, records: list[db.FileRecord]) -> int:
    """Align bundle destinations and propagate the strictest security flag."""
    bundle_groups: dict[str, list[db.FileRecord]] = defaultdict(list)
    for record in records:
        if record.bundle_id is not None:
            bundle_groups[record.bundle_id].append(record)

    for members in bundle_groups.values():
        members.sort(key=lambda member: member.id)
        canonical_target = next(
            (
                member.target_rel_path
                for member in members
                if member.status == FileStatus.APPLIED.value and member.target_rel_path
            ),
            None,
        )
        if canonical_target is None:
            canonical_target = next(
                (
                    member.target_rel_path
                    for member in members
                    if member.status == FileStatus.PLANNED.value and member.target_rel_path
                ),
                None,
            )
        strictest_flag = strictest_security_flag(*(member.security_flag for member in members))
        for member in members:
            updates: dict[str, object] = {}
            target = None if member.status == FileStatus.INSIDE_BUNDLE.value else canonical_target
            if (
                member.status not in (FileStatus.APPLIED.value, FileStatus.SUPPRESSED.value)
                and member.target_rel_path != target
            ):
                updates["target_rel_path"] = target
                member.target_rel_path = target
            if member.security_flag != strictest_flag:
                updates["security_flag"] = strictest_flag
                member.security_flag = strictest_flag
            if member.status == FileStatus.PLANNED.value and canonical_target is None:
                updates["status"] = FileStatus.EXCLUDED_MEDIA.value
                member.status = FileStatus.EXCLUDED_MEDIA.value
            if updates:
                db.update_fields(conn, member.id, **updates)
    return len(bundle_groups)


def _supersede_rows_inside_opaque_folders(conn: sqlite3.Connection, records: list[db.FileRecord]) -> int:
    """Stand down individual rows that an opaque directory row now covers."""
    indexed_parents = {str(parent) for record in records for parent in Path(record.source_path).parents}
    roots = [
        (f"{record.source_path.rstrip('/')}/", record)
        for record in records
        if record.status in (FileStatus.PLANNED.value, FileStatus.APPLIED.value)
        and (record.source_path.rstrip("/") in indexed_parents or Path(record.source_path).is_dir())
    ]
    if not roots:
        return 0

    for prefix, root in roots:
        strictest_flag = strictest_security_flag(
            *(record.security_flag for record in records if record is root or record.source_path.startswith(prefix))
        )
        if root.security_flag != strictest_flag:
            db.update_fields(conn, root.id, security_flag=strictest_flag)
            root.security_flag = strictest_flag

    superseded = 0
    for record in records:
        if record.status != FileStatus.PLANNED.value or not any(
            record.source_path.startswith(prefix) for prefix, _ in roots
        ):
            continue
        db.update_fields(
            conn,
            record.id,
            status=FileStatus.INSIDE_BUNDLE.value,
            target_rel_path=None,
            target_file_name=None,
        )
        record.status = FileStatus.INSIDE_BUNDLE.value
        record.target_rel_path = None
        record.target_file_name = None
        superseded += 1

    return superseded


def _propagate_duplicate_security(conn: sqlite3.Connection, records: list[db.FileRecord]) -> int:
    """Raise canonical-copy security to that of any matching duplicate."""
    active_statuses = (
        FileStatus.PLANNED.value,
        FileStatus.APPLIED.value,
        FileStatus.INSIDE_BUNDLE.value,
    )
    dup_statuses = (FileStatus.DUPLICATE.value, FileStatus.SUPPRESSED.value)
    all_relevant = (*active_statuses, *dup_statuses)

    groups: dict[str, list[db.FileRecord]] = defaultdict(list)
    for record in records:
        if record.sha256 and record.status in all_relevant:
            groups[record.sha256].append(record)

    updated = 0
    for members in groups.values():
        if not any(member.status in dup_statuses for member in members):
            continue
        strictest_flag = strictest_security_flag(*(member.security_flag for member in members))
        for member in members:
            if member.status in active_statuses and member.security_flag != strictest_flag:
                db.update_fields(conn, member.id, security_flag=strictest_flag)
                member.security_flag = strictest_flag
                updated += 1
    return updated


def _keeps_original_name(record: db.FileRecord) -> bool:
    """Return True when a record's file name must remain unchanged."""
    return (
        record.is_signed_immutable
        or naming.is_signature_artifact(record.file_name)
        or Path(record.source_path).is_dir()
    )


def _enforce_unique_target_names(conn: sqlite3.Connection, records: list[db.FileRecord]) -> int:
    """Guarantee no two planned files claim the same destination name."""
    taken: dict[str, set[str]] = defaultdict(set)
    for record in records:
        if record.status == FileStatus.APPLIED.value and record.target_rel_path is not None and record.target_file_name:
            taken[record.target_rel_path].add(record.target_file_name)
    renamed = 0

    for record in sorted(records, key=lambda item: item.id):
        if record.status != FileStatus.PLANNED.value or record.target_rel_path is None:
            continue
        if _keeps_original_name(record):
            taken[record.target_rel_path].add(record.target_file_name)
            continue
        unique = naming.disambiguate(record.target_file_name, taken[record.target_rel_path], record.source_path)
        if unique != record.target_file_name:
            db.update_fields(conn, record.id, target_file_name=unique)
            record.target_file_name = unique
            renamed += 1
        taken[record.target_rel_path].add(unique)

    return renamed


class PlanInvariantError(RuntimeError):
    """A finished plan violates a guarantee the planner is supposed to enforce."""


def _assert_plan_invariants(records: list[db.FileRecord], document_extensions: list[str]) -> None:
    """Re-check planner guarantees before any report is written.

    Raises:
        PlanInvariantError: If any guarantee is broken.
    """
    violations: list[str] = []

    for record in records:
        if record.media_class == MediaClass.REGULAR_MEDIA.value and (
            record.ext and f".{record.ext}" in document_extensions
        ):
            violations.append(f"document dropped as bulk media: {record.source_path}")

    seen: dict[tuple[str, str], db.FileRecord] = {}
    for record in records:
        if record.status != FileStatus.PLANNED.value or record.target_rel_path is None:
            continue
        key = (record.target_rel_path, record.target_file_name)
        earlier = seen.get(key)
        if earlier is None:
            seen[key] = record
        elif not (record.is_signed_immutable and earlier.is_signed_immutable):
            violations.append(
                f"destination collision: {earlier.source_path} and {record.source_path} both claim "
                f"{record.target_rel_path}/{record.target_file_name}"
            )

    for record in records:
        if record.status != FileStatus.PLANNED.value:
            continue
        if naming.is_signature_artifact(record.file_name) and record.target_file_name != record.file_name:
            violations.append(
                f"signed file renamed: {record.source_path} would be written as {record.target_file_name!r}"
            )

    if violations:
        raise PlanInvariantError("; ".join(violations))


def _write_migration_plan_csv(records: list[db.FileRecord], path: Path) -> None:
    """Write the full migration plan CSV."""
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


def _write_content_review_csv(records: list[db.FileRecord], path: Path) -> None:
    """Write a local-only queue of opaque names without document text."""
    common.ensure_parent_dir(path)
    if path.is_symlink():
        raise OSError(f"Refusing a symlink report destination: {path}")
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as handle:
            fd = -1
            writer = csv.writer(handle)
            writer.writerow(["id", "status", "vault_path", "review_kind"])
            for record in records:
                if (
                    record.status not in (FileStatus.APPLIED.value, FileStatus.PLANNED.value)
                    or not record.target_rel_path
                ):
                    continue
                name = record.target_file_name or record.file_name
                if not naming.needs_content_review(name):
                    continue
                kind = (
                    "signed_immutable"
                    if record.is_signed_immutable or naming.is_signature_artifact(name)
                    else ("bundle" if record.bundle_id is not None else "content_review")
                )
                writer.writerow([record.id, record.status, str(Path(record.target_rel_path) / name), kind])
        if path.is_symlink():
            raise OSError(f"Refusing a symlink report destination: {path}")
        os.replace(temporary, path)
    finally:
        if fd != -1:
            os.close(fd)
        if temporary.exists():
            temporary.unlink()


def _needs_llm_candidates(records: list[db.FileRecord]) -> list[db.FileRecord]:
    """Select `needs_llm` rows eligible for `needs_llm.json` and AI batch classification."""
    return [
        record
        for record in records
        if record.status in (FileStatus.PLANNED.value, FileStatus.APPLIED.value)
        and record.classification_source == ClassificationSource.NEEDS_LLM.value
        and record.security_flag != SecurityFlag.NEVER_SEND_TO_LLM.value
    ]


def _write_needs_llm_json(
    candidates: list[db.FileRecord], path: Path, suggestions: dict[int, dict] | None = None
) -> None:
    """Write the `needs_llm` tail, merging any AI batch-classifier suggestions."""
    if suggestions is None:
        suggestions = {}

    items = []
    for record in candidates:
        item = {
            "id": record.id,
            "status": record.status,
            "source_path": record.source_path,
            "file_name": record.file_name,
        }
        if record.status == FileStatus.APPLIED.value:
            item["vault_path"] = f"{record.target_rel_path}/{record.target_file_name}"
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
    """Write the regular-media exclusion report."""
    common.ensure_parent_dir(path)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["source_path", "file_name", "reason"])
        for record in records:
            if record.classification_source == ClassificationSource.EXCLUDED_MEDIA.value:
                writer.writerow([record.source_path, record.file_name, record.media_class])


def _write_taxonomy_diff(records: list[db.FileRecord], path: Path) -> None:
    """Write a statistical taxonomy-expansion proposal for the `needs_llm` tail."""
    clusters: dict[str, list[str]] = defaultdict(list)
    for record in records:
        if (
            record.status in (FileStatus.PLANNED.value, FileStatus.APPLIED.value)
            and record.classification_source == ClassificationSource.NEEDS_LLM.value
        ):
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


def _learned_source_routes(applied: object) -> dict[str, str]:
    """Learn source-folder destinations from manual reclassifications in the index."""
    targets: dict[str, set[str]] = defaultdict(set)
    manual: set[str] = set()
    for record in applied:
        if record.bundle_id is not None or not record.target_rel_path:
            continue
        source_dir = str(Path(record.source_path).parent)
        targets[source_dir].add(record.target_rel_path)
        if record.classification_source == ClassificationSource.MANUAL.value:
            manual.add(source_dir)
    return {source_dir: next(iter(targets[source_dir])) for source_dir in manual if len(targets[source_dir]) == 1}


def _apply_record_outcome(
    conn: sqlite3.Connection,
    record: db.FileRecord,
    outcome: ClassificationOutcome,
    folder_aliases: dict[str, str],
    learned_routes: dict[str, str],
) -> None:
    """Persist one record's classification outcome according to its lifecycle state."""
    match record.status:
        case FileStatus.APPLIED.value:
            security_flag = strictest_security_flag(record.security_flag, outcome.security_flag)
            if security_flag != record.security_flag:
                db.update_fields(conn, record.id, security_flag=security_flag)
        case FileStatus.SUPPRESSED.value:
            security_flag = strictest_security_flag(record.security_flag, outcome.security_flag)
            db.update_fields(conn, record.id, security_flag=security_flag)
        case FileStatus.DUPLICATE.value:
            db.update_fields(conn, record.id, security_flag=outcome.security_flag)
        case _:
            target_rel_path = outcome.target_rel_path
            classification_source = outcome.classification_source
            confidence = outcome.confidence
            learned = learned_routes.get(str(Path(record.source_path).parent))
            if (
                learned
                and target_rel_path is not None
                and record.bundle_id is None
                and not outcome.override_learned_route
            ):
                target_rel_path, classification_source, confidence = learned, ClassificationSource.LEARNED.value, 0.95
            db.update_fields(
                conn,
                record.id,
                media_class=outcome.media_class,
                target_rel_path=db.resolve_folder_alias(folder_aliases, target_rel_path),
                target_file_name=outcome.target_file_name,
                security_flag=outcome.security_flag,
                classification_source=classification_source,
                confidence=confidence,
                status=(
                    FileStatus.EXCLUDED_MEDIA.value if outcome.target_rel_path is None else FileStatus.PLANNED.value
                ),
            )


def refresh_reports(conn: sqlite3.Connection) -> Path:
    """Export all index-derived reports without reclassifying any records.

    Args:
        conn: Open vault database connection.

    Returns:
        Path to the refreshed `migration_plan.csv`.
    """
    reports_dir = common.get_reports_dir("plan")
    reports_dir.mkdir(parents=True, exist_ok=True)
    records = list(db.iter_all(conn))
    candidates = _needs_llm_candidates(records)
    needs_llm_json = reports_dir / "needs_llm.json"
    suggestions: dict[int, dict] = {}
    try:
        previous = json.loads(needs_llm_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        previous = []
    candidate_ids = {record.id for record in candidates}
    for item in previous if isinstance(previous, list) else []:
        if isinstance(item, dict) and item.get("id") in candidate_ids and "suggested_target_rel_path" in item:
            suggestions[item["id"]] = item
    _write_migration_plan_csv(records, reports_dir / "migration_plan.csv")
    _write_needs_llm_json(candidates, needs_llm_json, suggestions)
    _write_excluded_media_csv(records, reports_dir / "excluded_media_report.csv")
    _write_taxonomy_diff(records, reports_dir / "taxonomy_diff.yaml")
    _write_content_review_csv(records, reports_dir / "needs_content_review.csv")
    return reports_dir / "migration_plan.csv"


def build_plan(
    conn: sqlite3.Connection, config: common.VaultConfigInput, rules: dict, media_filter: dict
) -> PlanResult:
    """Classify every scanned file and write the migration-plan reports.

    Args:
        conn: Open database connection.
        config: Parsed `config.local.yaml` mapping.
        rules: Parsed `config/rules.yaml` document.
        media_filter: Parsed `config/media_filter.yaml` document.

    Returns:
        A `PlanResult` with final counts and report paths.
    """
    db.suppress_deleted_content(conn)
    conn.commit()
    dedup.mark_duplicates(
        conn,
        lambda record: classify_file(record.source_path, record.file_name, rules, media_filter).target_rel_path is None,
    )
    folder_aliases = db.load_folder_aliases(conn)
    learned_routes = _learned_source_routes(db.iter_all(conn, status=FileStatus.APPLIED.value))

    for record in list(db.iter_all(conn)):
        outcome = classify_file(
            record.source_path,
            record.file_name,
            rules,
            media_filter,
            preserve_name=_keeps_original_name(record),
            created_at_orig=record.created_at_orig,
        )
        _apply_record_outcome(conn, record, outcome, folder_aliases, learned_routes)

    cfg = common.ensure_config_dict(config)
    if cfg.get("vault_root"):
        dedup.mark_duplicate_folders(conn, common.get_vault_root(cfg))
    final_records = list(db.iter_all(conn))
    _supersede_rows_inside_opaque_folders(conn, final_records)
    bundle_count = _enforce_bundle_consistency(conn, final_records)
    while _propagate_duplicate_security(conn, final_records):
        _supersede_rows_inside_opaque_folders(conn, final_records)
        _enforce_bundle_consistency(conn, final_records)
    _enforce_unique_target_names(conn, final_records)
    _assert_plan_invariants(final_records, media_filter.get("document_extensions", []))

    needs_llm_candidates = _needs_llm_candidates(final_records)
    dial_suggestions: dict[int, dict] = {}
    warnings: list[str] = []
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
            message = f"plan: skipping DIAL batch classification: {exc}"
            warnings.append(message)
            logger.warning(message)

    reports_dir = common.get_reports_dir("plan")
    reports_dir.mkdir(parents=True, exist_ok=True)
    migration_plan_csv = reports_dir / "migration_plan.csv"
    needs_llm_json = reports_dir / "needs_llm.json"
    taxonomy_diff_yaml = reports_dir / "taxonomy_diff.yaml"
    excluded_media_csv = reports_dir / "excluded_media_report.csv"

    _write_migration_plan_csv(final_records, migration_plan_csv)
    _write_needs_llm_json(needs_llm_candidates, needs_llm_json, dial_suggestions)
    _write_excluded_media_csv(final_records, excluded_media_csv)
    _write_taxonomy_diff(final_records, taxonomy_diff_yaml)
    _write_content_review_csv(final_records, reports_dir / "needs_content_review.csv")

    return PlanResult(
        total_files=len(final_records),
        duplicates=sum(1 for record in final_records if record.status == FileStatus.DUPLICATE.value),
        bundles=bundle_count,
        needs_llm=sum(
            1
            for record in final_records
            if record.status in (FileStatus.PLANNED.value, FileStatus.APPLIED.value)
            and record.classification_source == ClassificationSource.NEEDS_LLM.value
        ),
        excluded_media=sum(
            1 for record in final_records if record.classification_source == ClassificationSource.EXCLUDED_MEDIA.value
        ),
        dial_classified=len(dial_suggestions),
        migration_plan_csv=migration_plan_csv,
        needs_llm_json=needs_llm_json,
        taxonomy_diff_yaml=taxonomy_diff_yaml,
        excluded_media_csv=excluded_media_csv,
        warnings=warnings,
    )
