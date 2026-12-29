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
import os
import sqlite3
import sys
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path

from scripts.core import common, db, dial_api, naming

_FALLBACK_TARGET_REL_PATH = "99_QUARANTINE_AND_REVIEW"
_EXAMPLE_PATHS_PER_CLUSTER = 5
_SECURITY_RANK = {"normal": 0, "never_sync_to_onedrive": 1, "never_send_to_llm": 2}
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
        override_learned_route: Whether an explicit rule takes priority over a
            destination learned from previously moved files in the source folder.
    """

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
        True if the file matches a junk name, name pattern or path pattern.
    """
    return (
        file_name in media_filter.get("system_junk_filenames", [])
        or common.match_any_pattern(media_filter.get("system_junk_filename_patterns", []), file_name)
        or common.match_any_pattern(media_filter.get("system_junk_path_patterns", []), source_path)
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
        preserve_name: True if this row's name must survive verbatim -
            a cryptographically signed bundle member (the File Bundling hard
            rule) or an opaque directory copied as one tree. `file_name` is
            also re-checked here for a signature suffix, so a compound name
            like `x.pdf.asice.zip` is protected even if it was recorded before
            `bundle.detect_bundles` learned to recognize it.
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

    is_junk = is_system_junk(file_name, source_path, media_filter)
    if is_junk:
        return ClassificationOutcome(
            media_class="system_junk",
            target_rel_path=None,
            target_file_name=file_name,
            security_flag=security_flag,
            classification_source="excluded_media",
            confidence=1.0,
        )

    keep_name = preserve_name or naming.is_signature_artifact(file_name)

    for category in rules.get("categories", []):
        if common.match_any_pattern(category.get("patterns", []), source_path):
            override_learned_route = category.get("override_learned_route", False)
            if not isinstance(override_learned_route, bool):
                raise ValueError(f"Rule {category.get('id')!r} has a non-boolean override_learned_route")
            category_flag = category.get("security_flag") or "normal"
            security_flag = max((security_flag, category_flag), key=_SECURITY_RANK.__getitem__)
            return ClassificationOutcome(
                media_class=category.get("media_class"),
                target_rel_path=category.get("target_rel_path"),
                target_file_name=(
                    file_name if keep_name else naming.compute_target_file_name(file_name, created_at_orig)
                ),
                security_flag=security_flag,
                classification_source="rule",
                confidence=0.9,
                override_learned_route=override_learned_route,
            )

    ext = Path(file_name).suffix.lower()
    is_regular_media = ext not in media_filter.get("document_extensions", []) and (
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
        # Unclassified: the original name is the only clue left, so it is kept
        # rather than normalized - only shortened if it would not be writable.
        target_file_name=file_name if keep_name else naming.fit_to_budget(file_name),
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
        needs_llm: Planned or quarantined applied rows with `classification_source == "needs_llm"`.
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
    """Align bundle destinations and propagate the strictest security flag.

    The first planned member with a destination chooses the folder, so an
    excluded or duplicate first member cannot invalidate a planned sibling.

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
        canonical_target = next(
            (member.target_rel_path for member in members if member.status == "applied" and member.target_rel_path),
            None,
        )
        if canonical_target is None:
            canonical_target = next(
                (member.target_rel_path for member in members if member.status == "planned" and member.target_rel_path),
                None,
            )
        strictest_flag = max((member.security_flag for member in members), key=_SECURITY_RANK.__getitem__)
        for member in members:
            updates = {}
            target = None if member.status == "inside_bundle" else canonical_target
            if member.status not in ("applied", "suppressed") and member.target_rel_path != target:
                updates["target_rel_path"] = target
                member.target_rel_path = target
            if member.security_flag != strictest_flag:
                updates["security_flag"] = strictest_flag
                member.security_flag = strictest_flag
            if member.status == "planned" and canonical_target is None:
                updates["status"] = "excluded_media"
                member.status = "excluded_media"
            if updates:
                db.update_fields(conn, member.id, **updates)
    return len(bundle_groups)


def _supersede_rows_inside_opaque_folders(conn: sqlite3.Connection, records: list[db.FileRecord]) -> int:
    """Stand down individual rows that an opaque directory row now covers.

    A directory only becomes one opaque row once `bundle.detect_bundles`
    learns to recognize it, and a re-scan adds that row without removing the
    per-file rows an earlier scan wrote - `upsert` never deletes. Left alone,
    both representations plan at once and the directory gets copied as a tree
    *and* flattened file by file. These rows are marked rather than deleted so
    the index keeps a record of what was once scanned.

    Args:
        conn: Open database connection.
        records: All current file records.

    Returns:
        The number of rows stood down.
    """
    # Indexed ancestors identify a directory row even after its source was deleted.
    indexed_parents = {str(parent) for record in records for parent in Path(record.source_path).parents}
    roots = [
        (f"{record.source_path.rstrip('/')}/", record)
        for record in records
        if record.status in ("planned", "applied")
        and (record.source_path.rstrip("/") in indexed_parents or Path(record.source_path).is_dir())
    ]
    if not roots:
        return 0

    for prefix, root in roots:
        strictest_flag = max(
            (record.security_flag for record in records if record is root or record.source_path.startswith(prefix)),
            key=_SECURITY_RANK.__getitem__,
        )
        if root.security_flag != strictest_flag:
            db.update_fields(conn, root.id, security_flag=strictest_flag)
            root.security_flag = strictest_flag

    superseded = 0
    for record in records:
        if record.status != "planned" or not any(record.source_path.startswith(prefix) for prefix, _ in roots):
            continue
        db.update_fields(conn, record.id, status="inside_bundle", target_rel_path=None, target_file_name=None)
        record.status = "inside_bundle"
        record.target_rel_path = None
        record.target_file_name = None
        superseded += 1

    return superseded


def _propagate_duplicate_security(conn: sqlite3.Connection, records: list[db.FileRecord]) -> int:
    """Raise canonical-copy security to that of any matching duplicate.

    Args:
        conn: Open database connection.
        records: Current file records, including stood-down opaque children.

    Returns:
        The number of canonical records whose security flag was raised.
    """
    groups: dict[str, list[db.FileRecord]] = defaultdict(list)
    for record in records:
        if record.sha256 and record.status in ("planned", "applied", "inside_bundle", "duplicate", "suppressed"):
            groups[record.sha256].append(record)

    updated = 0
    for members in groups.values():
        if not any(member.status in ("duplicate", "suppressed") for member in members):
            continue
        strictest_flag = max((member.security_flag for member in members), key=_SECURITY_RANK.__getitem__)
        for member in members:
            if member.status in ("planned", "applied", "inside_bundle") and member.security_flag != strictest_flag:
                db.update_fields(conn, member.id, security_flag=strictest_flag)
                member.security_flag = strictest_flag
                updated += 1
    return updated


def _keeps_original_name(record: db.FileRecord) -> bool:
    """Check whether a row's name may not be altered for any reason.

    Args:
        record: File record to test.

    Returns:
        True for a signed bundle member, a name carrying a signature suffix,
        or an opaque directory copied as one tree.
    """
    return (
        record.is_signed_immutable
        or naming.is_signature_artifact(record.file_name)
        or Path(record.source_path).is_dir()
    )


def _enforce_unique_target_names(conn: sqlite3.Connection, records: list[db.FileRecord]) -> int:
    """Guarantee that no two planned files claim the same destination name.

    Shortening a long name discards exactly the trailing text that
    distinguishes two revisions of one document, so distinct sources can
    normalize to the same name. Resolving that here rather than in `apply`
    keeps `reports/migration_plan.csv` an honest preview: the reviewer sees
    the name the file will actually get. A row whose name may not be altered
    is skipped, and a collision between two of those is left for `apply` to
    report for a human to resolve.

    Args:
        conn: Open database connection.
        records: All current file records, after bundle folders are aligned.

    Returns:
        The number of records whose `target_file_name` had to be changed.
    """
    taken: dict[str, set[str]] = defaultdict(set)
    for record in records:
        if record.status == "applied" and record.target_rel_path is not None and record.target_file_name:
            taken[record.target_rel_path].add(record.target_file_name)
    renamed = 0

    for record in sorted(records, key=lambda item: item.id):
        if record.status != "planned" or record.target_rel_path is None:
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
    """Re-check the guarantees `build_plan` makes, before any report is written.

    These are not input validations - each one is already enforced upstream, so
    a violation means a defect in that enforcement rather than an awkward file.
    Failing loudly here keeps a silently wrong plan from being reviewed and
    approved as if it were correct. Two signed files that genuinely share a name
    in one folder are the one exempt case: their names may not be changed, and
    `apply` reports that pair for a human to resolve.

    Args:
        records: All current file records.
        document_extensions: Extensions that must never be dropped as bulk
            media. Junk exclusion still applies: a `.md` inside a downloaded
            source tree is junk by path, not a personal document.

    Raises:
        PlanInvariantError: If any guarantee is broken, listing each violation.
    """
    violations: list[str] = []

    for record in records:
        if record.media_class == "regular_media" and (record.ext and f".{record.ext}" in document_extensions):
            violations.append(f"document dropped as bulk media: {record.source_path}")

    seen: dict[tuple[str, str], db.FileRecord] = {}
    for record in records:
        if record.status != "planned" or record.target_rel_path is None:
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

    # Only a planned row has a destination to be wrong about; a duplicate or
    # excluded row carries no target_file_name and is never written.
    for record in records:
        if record.status != "planned":
            continue
        if naming.is_signature_artifact(record.file_name) and record.target_file_name != record.file_name:
            violations.append(
                f"signed file renamed: {record.source_path} would be written as {record.target_file_name!r}"
            )

    if violations:
        raise PlanInvariantError("; ".join(violations))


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


def _write_content_review_csv(records: list[db.FileRecord], path: Path) -> None:
    """Write a private, local-only queue of opaque names without document text."""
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
                if record.status not in ("applied", "planned") or not record.target_rel_path:
                    continue
                name = record.target_file_name or record.file_name
                if not naming.needs_content_review(name):
                    continue
                kind = "signed_immutable" if record.is_signed_immutable or naming.is_signature_artifact(name) else (
                    "bundle" if record.bundle_id is not None else "content_review"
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


def refresh_reports(conn: sqlite3.Connection) -> Path:
    """Export all index-derived reports without reclassifying any records.

    Suggestions from the previous `needs_llm.json` are kept for records that are
    still unclassified, so a refresh never discards an earlier DIAL result.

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


def _needs_llm_candidates(records: list[db.FileRecord]) -> list[db.FileRecord]:
    """Select the `needs_llm` rows eligible for `reports/needs_llm.json` and the DIAL call.

    This is the single shared filter: it is used both to build `reports/needs_llm.json`
    below and, in `build_plan`, to build the body of the optional DIAL batch-classification
    request, so a `never_send_to_llm` file can never reach either one.

    Args:
        records: All current file records.

    Returns:
        Unclassified `needs_llm` records not flagged `never_send_to_llm`: planned
        ones and applied copies still waiting in the quarantine folder.
    """
    return [
        record
        for record in records
        if record.status in ("planned", "applied")
        and record.classification_source == "needs_llm"
        and record.security_flag != "never_send_to_llm"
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
        item = {
            "id": record.id,
            "status": record.status,
            "source_path": record.source_path,
            "file_name": record.file_name,
        }
        if record.status == "applied":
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
        if record.status in ("planned", "applied") and record.classification_source == "needs_llm":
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
    """Learn source-folder destinations from manual reclassifications in the index.

    A source folder gets a route only when at least one of its applied copies was
    moved manually and all of its applied copies now live in the same vault folder.

    Args:
        applied: Applied file records.

    Returns:
        Source parent directory mapped to the vault folder for its new files.
    """
    targets: dict[str, set[str]] = defaultdict(set)
    manual: set[str] = set()
    for record in applied:
        if record.bundle_id is not None or not record.target_rel_path:
            continue
        source_dir = str(Path(record.source_path).parent)
        targets[source_dir].add(record.target_rel_path)
        if record.classification_source == "manual":
            manual.add(source_dir)
    return {source_dir: next(iter(targets[source_dir])) for source_dir in manual if len(targets[source_dir]) == 1}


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

    db.suppress_deleted_content(conn)
    conn.commit()
    dedup.mark_duplicates(
        conn,
        lambda record: classify_file(record.source_path, record.file_name, rules, media_filter).target_rel_path
        is None,
    )
    folder_aliases = db.load_folder_aliases(conn)
    learned_routes = _learned_source_routes(db.iter_all(conn, status="applied"))

    for record in list(db.iter_all(conn)):
        outcome = classify_file(
            record.source_path,
            record.file_name,
            rules,
            media_filter,
            preserve_name=_keeps_original_name(record),
            created_at_orig=record.created_at_orig,
        )
        if record.status == "applied":
            security_flag = max(record.security_flag, outcome.security_flag, key=_SECURITY_RANK.__getitem__)
            if security_flag != record.security_flag:
                db.update_fields(conn, record.id, security_flag=security_flag)
            continue
        if record.status == "suppressed":
            security_flag = max(record.security_flag, outcome.security_flag, key=_SECURITY_RANK.__getitem__)
            db.update_fields(conn, record.id, security_flag=security_flag)
            continue
        if record.status == "duplicate":
            db.update_fields(conn, record.id, security_flag=outcome.security_flag)
            continue
        target_rel_path = outcome.target_rel_path
        classification_source = outcome.classification_source
        confidence = outcome.confidence
        learned = learned_routes.get(str(Path(record.source_path).parent))
        if learned and target_rel_path is not None and record.bundle_id is None and not outcome.override_learned_route:
            target_rel_path, classification_source, confidence = learned, "learned", 0.95
        db.update_fields(
            conn,
            record.id,
            media_class=outcome.media_class,
            target_rel_path=db.resolve_folder_alias(folder_aliases, target_rel_path),
            target_file_name=outcome.target_file_name,
            security_flag=outcome.security_flag,
            classification_source=classification_source,
            confidence=confidence,
            status="excluded_media" if outcome.target_rel_path is None else "planned",
        )

    if config.get("vault_root"):
        dedup.mark_duplicate_folders(conn, common.get_vault_root(config))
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
        duplicates=sum(1 for record in final_records if record.status == "duplicate"),
        bundles=bundle_count,
        needs_llm=sum(
            1 for record in final_records
            if record.status in ("planned", "applied") and record.classification_source == "needs_llm"
        ),
        excluded_media=sum(1 for record in final_records if record.classification_source == "excluded_media"),
        dial_classified=len(dial_suggestions),
        migration_plan_csv=migration_plan_csv,
        needs_llm_json=needs_llm_json,
        taxonomy_diff_yaml=taxonomy_diff_yaml,
        excluded_media_csv=excluded_media_csv,
    )


def _self_check() -> None:
    """Exercise classification, bundle safety, and candidate filtering.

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
                "target_rel_path": "02_FINANCE_AND_TAX/01_Banks",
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
        "document_extensions": [".pdf", ".docx"],
        "system_junk_filename_patterns": [r"^~\$"],
        "keep_exceptions": {
            "path_patterns": [r"/renovation_photos/"],
            "filename_patterns": [],
        },
    }

    rule_match = classify_file(
        "/Users/x/bank/statement.pdf", "statement.pdf", rules, media_filter, created_at_orig="2023-04-15T10:00:00"
    )
    assert rule_match.classification_source == "rule"
    assert rule_match.target_rel_path == "02_FINANCE_AND_TAX/01_Banks"
    assert rule_match.security_flag == "never_sync_to_onedrive"
    assert rule_match.target_file_name == "2023-04-15_statement.pdf"

    rule_match_dated_name = classify_file(
        "/Users/x/bank/2021-01-02_old_statement.pdf", "2021-01-02_old_statement.pdf", rules, media_filter
    )
    assert rule_match_dated_name.target_file_name == "2021-01-02_old_statement.pdf"

    rule_match_bundle_member = classify_file(
        "/Users/x/bank/statement.pdf",
        "statement.pdf",
        rules,
        media_filter,
        preserve_name=True,
        created_at_orig="2023-04-15T10:00:00",
    )
    assert rule_match_bundle_member.target_file_name == "statement.pdf"

    compound_signature = classify_file(
        "/Users/x/bank/complaint.pdf.asice.zip",
        "complaint.pdf.asice.zip",
        rules,
        media_filter,
        created_at_orig="2023-04-15T10:00:00",
    )
    assert compound_signature.target_file_name == "complaint.pdf.asice.zip"

    document_in_media_dir = classify_file("/Users/x/Downloads/bank_transfer_01.pdf", "bank_transfer_01.pdf", rules, media_filter)
    assert document_in_media_dir.classification_source == "needs_llm"

    junk_by_pattern = classify_file("/Users/x/bank/~$statement.docx", "~$statement.docx", rules, media_filter)
    assert junk_by_pattern.media_class == "system_junk"

    stricter_flag_wins = classify_file("/Users/x/secrets/bank/key.txt", "key.txt", rules, media_filter)
    assert stricter_flag_wins.security_flag == "never_send_to_llm"
    assert stricter_flag_wins.classification_source == "needs_llm"

    category_security_override = classify_file("/Users/x/vault_keys/sign.p12", "sign.p12", rules, media_filter)
    assert category_security_override.security_flag == "never_send_to_llm"
    assert category_security_override.classification_source == "rule"
    assert classify_file("/Users/x/bank/vault_keys/sign.p12", "sign.p12", rules, media_filter).security_flag == (
        "never_send_to_llm"
    )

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

    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA_SQL)
    try:
        for index, (status, target, flag) in enumerate(
            (
                ("excluded_media", None, "normal"),
                ("planned", "documents", "normal"),
                ("duplicate", None, "never_send_to_llm"),
            )
        ):
            db.upsert_file_record(
                conn,
                db.FileRecord(
                    source_id="example",
                    source_path=f"/example/{index}.pdf",
                    file_name=f"{index}.pdf",
                    ext="pdf",
                    size_bytes=1,
                    bundle_id="example-bundle",
                    status=status,
                    target_rel_path=target,
                    security_flag=flag,
                    classification_source="needs_llm",
                ),
            )
        records = list(db.iter_all(conn))
        assert _enforce_bundle_consistency(conn, records) == 1
        assert all(record.security_flag == "never_send_to_llm" for record in records)
        assert records[1].target_rel_path == "documents" and records[1].status == "planned"
        records[1].security_flag = "normal"
        records[0].security_flag = "normal"
        records[2].security_flag = "normal"
        records[0].status = "inside_bundle"
        assert _needs_llm_candidates(records) == [records[1]]
    finally:
        conn.close()

    from tempfile import TemporaryDirectory
    from unittest.mock import patch

    with TemporaryDirectory() as tmp_dir:
        root = Path(tmp_dir)
        opaque = root / "example.asice"
        opaque.mkdir()
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA_SQL)
        try:
            for source, digest in (
                (opaque, None),
                (opaque / "inside.pdf", "inside"),
                (root / "ordinary.pdf", "shared"),
                (root / "duplicate.pdf", "shared"),
            ):
                db.upsert_file_record(
                    conn,
                    db.FileRecord(
                        source_id="example",
                        source_path=str(source),
                        file_name=source.name,
                        ext=source.suffix.lstrip("."),
                        size_bytes=1,
                        sha256=digest,
                        classification_source="needs_llm",
                    ),
                )
            with patch.object(common, "get_repo_root", return_value=root):
                result = build_plan(conn, {"dial_api": {"enabled": False}}, {"categories": []}, {})
            rows = list(db.iter_all(conn))
            assert {row.status for row in rows} == {"planned", "inside_bundle", "duplicate"}
            assert result.needs_llm == 2
            assert len(json.loads(result.needs_llm_json.read_text(encoding="utf-8"))) == 2
            proposals = common.load_yaml(result.taxonomy_diff_yaml)["proposals"]
            assert sum(proposal["file_count"] for proposal in proposals) == 2
        finally:
            conn.close()

        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA_SQL)
        try:
            for source, digest, bundle_id in (
                (opaque, None, "opaque-bundle"),
                (root / "paired.pdf", None, "opaque-bundle"),
                (opaque / "secret-inside.pdf", "inside-secret", None),
                (root / "canonical.pdf", "duplicate-content", None),
                (root / "secret-duplicate.pdf", "duplicate-content", None),
            ):
                db.upsert_file_record(
                    conn,
                    db.FileRecord(
                        source_id="example",
                        source_path=str(source),
                        file_name=source.name,
                        ext=source.suffix.lstrip("."),
                        size_bytes=1,
                        sha256=digest,
                        bundle_id=bundle_id,
                    ),
                )
            with patch.object(common, "get_repo_root", return_value=root):
                build_plan(conn, {"dial_api": {"enabled": False}}, {"never_send_to_llm": ["secret"]}, {})
            records = {record.file_name: record for record in db.iter_all(conn)}
            assert records["secret-inside.pdf"].status == "inside_bundle"
            assert records["secret-inside.pdf"].target_rel_path is None
            assert records["example.asice"].security_flag == "never_send_to_llm"
            assert records["paired.pdf"].security_flag == "never_send_to_llm"
            assert records["canonical.pdf"].security_flag == "never_send_to_llm"
            assert records["secret-duplicate.pdf"].status == "duplicate"
        finally:
            conn.close()

    print("plan.classify_file self-check passed.")


if __name__ == "__main__":
    _self_check()
