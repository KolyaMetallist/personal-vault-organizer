"""Fill a content-review report from a declarative YAML routes file."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import ValidationError

from scripts.core.domain.schemas import RoutesFileModel
from scripts.core.infra import common, fs_safe

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NUMBER_SUFFIX = re.compile(r"_(\d+)$")


class ContentPlanError(Exception):
    """The routes file or review report cannot be used safely."""


@dataclass(frozen=True)
class Route:
    """One ordered routing rule; every given condition must match."""

    folder: str
    path_prefix: str | None = None
    name_pattern: re.Pattern[str] | None = None

    def matches(self, rel_path: str) -> bool:
        """Return whether a vault-relative file path satisfies this rule."""
        if self.path_prefix and not rel_path.startswith(self.path_prefix):
            return False
        return not (self.name_pattern and not self.name_pattern.search(PurePosixPath(rel_path).name))


@dataclass(frozen=True)
class RoutesFile:
    """Parsed routes, renames, and forced dates."""

    routes: list[Route] = field(default_factory=list)
    renames: dict[str, str] = field(default_factory=dict)
    dates: dict[str, str] = field(default_factory=dict)

    def folder_for(self, rel_path: str) -> str | None:
        """Return the first matching route's folder."""
        return next((route.folder for route in self.routes if route.matches(rel_path)), None)


@dataclass
class _Plan:
    folder: str | None
    name: str | None
    document_date: str | None
    date: str | None = None


def _valid_date(value: object) -> str | None:
    """Validate an ISO calendar date string in `(1950, today]`."""
    if isinstance(value, str) and _ISO_DATE.match(value) and "1950" < value <= date.today().isoformat():
        return value
    return None


def load_routes(path: Path) -> RoutesFile:
    """Load and validate a routes YAML file using `RoutesFileModel`.

    Args:
        path: YAML file with optional `routes`, `renames`, and `dates` sections.

    Returns:
        Parsed routes file.

    Raises:
        ContentPlanError: If a section has an invalid shape.
    """
    data = common.load_yaml(path)
    normalized = {
        **data,
        "routes": data.get("routes") or [],
        "renames": data.get("renames") or {},
        "dates": data.get("dates") or {},
    }
    try:
        model = RoutesFileModel.model_validate(normalized)
    except ValidationError as exc:
        raise ContentPlanError(str(exc)) from exc
    routes = [
        Route(
            entry.folder,
            entry.path_prefix,
            re.compile(entry.name, re.IGNORECASE) if entry.name else None,
        )
        for entry in model.routes
    ]
    return RoutesFile(
        routes,
        {fs_safe.nfc(str(key)): value for key, value in model.renames.items()},
        {fs_safe.nfc(str(key)): value for key, value in model.dates.items()},
    )


def _recognized_dates(recognition_path: Path | None) -> dict[str, str]:
    """Read validated `doc_date` hints from an optional recognition report."""
    if recognition_path is None:
        return {}
    try:
        report = fs_safe.read_json_no_symlink(recognition_path, private_label="Recognition report")
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, fs_safe.UnsafePathError) as exc:
        raise ContentPlanError(f"Cannot read recognition report: {exc}") from exc
    items = report.get("items", []) if isinstance(report, dict) else None
    if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
        raise ContentPlanError("Recognition report has an invalid `items` list")
    found: dict[str, str] = {}
    for item in items:
        value = _valid_date((item.get("dial") or {}).get("doc_date"))
        if value:
            found[item["path"]] = value
    return found


def _with_suffix(rel_path: str) -> str:
    """Increment or append a numeric collision suffix before the extension."""
    stem, ext = os.path.splitext(rel_path)
    match = _NUMBER_SUFFIX.search(stem)
    stem = _NUMBER_SUFFIX.sub(f"_{int(match.group(1)) + 1}", stem) if match else f"{stem}_2"
    return stem + ext


def plan_review(
    review: dict[str, Any], routes: RoutesFile, vault_root: Path, recognition_path: Path | None = None
) -> list[tuple[str, str]]:
    """Fill suggested folders, names, and dates in a content-review manifest in place.

    Args:
        review: Parsed content-review report; updated in place.
        routes: Parsed routes file.
        vault_root: Vault root used to detect existing names.
        recognition_path: Optional `<report>-recognition.json` with AI dates.

    Returns:
        `(current_path, planned_path)` for each changed entry.

    Raises:
        ContentPlanError: If paired files are routed to different folders.
    """
    recognized = _recognized_dates(recognition_path)
    plans: dict[str, _Plan] = {}
    prefixes = {entry["current_path"]: entry.get("date_prefix") for entry in review["entries"]}
    for entry in review["entries"]:
        rel = entry["current_path"]
        current = PurePosixPath(rel)
        folder = routes.folder_for(rel)
        if folder == str(current.parent):
            folder = None
        name = document_date = chosen = None
        description = routes.renames.get(fs_safe.nfc(current.name))
        if description:
            prefix = entry.get("date_prefix")
            chosen = routes.dates.get(fs_safe.nfc(current.name)) or recognized.get(rel) or prefix
            document_date = chosen if chosen and chosen != prefix else None
            name = f"{chosen}_{description}{current.suffix}" if chosen else f"{description}{current.suffix}"
        plans[rel] = _Plan(folder, name, document_date, chosen)

    pairs: dict[tuple[str, str], list[str]] = {}
    for rel in plans:
        current = PurePosixPath(rel)
        pairs.setdefault((str(current.parent), current.stem), []).append(rel)
    for group in pairs.values():
        if len(group) < 2:
            continue
        if len({plans[rel].folder for rel in group}) > 1:
            raise ContentPlanError(f"Paired files are routed to different folders: {group}")
        named = next((plans[rel] for rel in group if plans[rel].name), None)
        if named is None:
            continue
        for rel in group:
            plans[rel].name = PurePosixPath(named.name).stem + PurePosixPath(rel).suffix
            plans[rel].date = named.date
            plans[rel].document_date = named.date if named.date and named.date != prefixes[rel] else None

    taken: set[str] = set()
    for rel, plan in plans.items():
        current = PurePosixPath(rel)
        target = f"{plan.folder or current.parent}/{plan.name or current.name}"
        while target.casefold() in taken or (
            target != rel and target not in plans and (vault_root / target).exists()
        ):
            target = _with_suffix(target)
            plan.name = PurePosixPath(target).name
        taken.add(target.casefold())

    changes = []
    for entry in review["entries"]:
        rel = entry["current_path"]
        plan = plans[rel]
        entry["suggested_folder"] = plan.folder
        entry["suggested_file_name"] = plan.name
        if plan.document_date:
            entry["document_date"] = plan.document_date
        else:
            entry.pop("document_date", None)
        if plan.folder or (plan.name and plan.name != PurePosixPath(rel).name):
            changes.append((rel, f"{plan.folder or PurePosixPath(rel).parent}/{plan.name or PurePosixPath(rel).name}"))
    return changes


def unknown_renames(review: dict[str, Any], routes: RoutesFile) -> list[str]:
    """Return rename keys that match no file in the review."""
    names = {fs_safe.nfc(PurePosixPath(entry["current_path"]).name) for entry in review["entries"]}
    return sorted(set(routes.renames) - names)


def write_private_json(path: Path, data: dict[str, Any]) -> None:
    """Atomically rewrite a private JSON report with `0600` permissions."""
    fs_safe.write_private_json_atomic(path, data)
