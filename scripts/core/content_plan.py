"""Fill a content-review report from a declarative YAML routes file.

The routes file replaces one-off per-folder scripts: it lists folder routes,
semantic renames and forced document dates. The filled report is still
validated and applied only by `content-apply`.
"""

from __future__ import annotations

import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path, PurePosixPath
from typing import Any

from scripts.core import common

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_NUMBER_SUFFIX = re.compile(r"_(\d+)$")


def _nfc(name: str) -> str:
    """Normalize a file name so NFD names from macOS match NFC keys from YAML."""
    return unicodedata.normalize("NFC", name)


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
        if self.name_pattern and not self.name_pattern.search(PurePosixPath(rel_path).name):
            return False
        return True


@dataclass(frozen=True)
class RoutesFile:
    """Parsed routes, renames and forced dates."""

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
    if isinstance(value, str) and _ISO_DATE.match(value) and "1950" < value <= date.today().isoformat():
        return value
    return None


def load_routes(path: Path) -> RoutesFile:
    """Load and validate a routes YAML file.

    Args:
        path: YAML file with optional `routes`, `renames` and `dates` sections.

    Returns:
        Parsed routes file.

    Raises:
        ContentPlanError: If a section has an invalid shape.
    """
    data = common.load_yaml(path)
    routes = []
    for index, raw in enumerate(data.get("routes") or []):
        if not isinstance(raw, dict) or not isinstance(raw.get("folder"), str) or not raw["folder"].strip("/"):
            raise ContentPlanError(f"Route #{index + 1} needs a folder")
        if not raw.get("path_prefix") and not raw.get("name"):
            raise ContentPlanError(f"Route #{index + 1} needs path_prefix or name")
        try:
            pattern = re.compile(raw["name"], re.IGNORECASE) if raw.get("name") else None
        except re.error as exc:
            raise ContentPlanError(f"Route #{index + 1} has an invalid name pattern: {exc}") from exc
        routes.append(Route(raw["folder"].strip("/"), raw.get("path_prefix"), pattern))
    renames = data.get("renames") or {}
    dates = data.get("dates") or {}
    if not isinstance(renames, dict) or not all(isinstance(v, str) and v for v in renames.values()):
        raise ContentPlanError("renames must map file names to descriptions")
    if not isinstance(dates, dict) or not all(_valid_date(v) for v in dates.values()):
        raise ContentPlanError("dates must map file names to past YYYY-MM-DD dates")
    return RoutesFile(
        routes,
        {_nfc(str(key)): value for key, value in renames.items()},
        {_nfc(str(key)): value for key, value in dates.items()},
    )


def _recognized_dates(recognition_path: Path | None) -> dict[str, str]:
    if recognition_path is None:
        return {}
    items = json.loads(recognition_path.read_text(encoding="utf-8")).get("items", [])
    found = {}
    for item in items:
        value = _valid_date((item.get("dial") or {}).get("doc_date"))
        if value:
            found[item["path"]] = value
    return found


def _with_suffix(rel_path: str) -> str:
    stem, ext = os.path.splitext(rel_path)
    match = _NUMBER_SUFFIX.search(stem)
    stem = _NUMBER_SUFFIX.sub(f"_{int(match.group(1)) + 1}", stem) if match else f"{stem}_2"
    return stem + ext


def plan_review(
    review: dict[str, Any], routes: RoutesFile, vault_root: Path, recognition_path: Path | None = None
) -> list[tuple[str, str]]:
    """Fill suggested folders, names and dates in a content-review manifest in place.

    Renamed files get `<date>_<description><ext>`; the date comes from `dates`,
    then from DIAL `doc_date`, then from the existing date prefix. Same-stem pairs
    (DOCX/PDF) share one name, and collisions get `_2`, `_3` suffixes.

    Args:
        review: Parsed content-review report; its entries are updated.
        routes: Parsed routes file.
        vault_root: Vault root used to detect existing names.
        recognition_path: Optional `<report>-recognition.json` with DIAL dates.

    Returns:
        `(current_path, planned_path)` for each changed entry.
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
        description = routes.renames.get(_nfc(current.name))
        if description:
            prefix = entry.get("date_prefix")
            chosen = routes.dates.get(_nfc(current.name)) or recognized.get(rel) or prefix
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
            # Each member's own date prefix decides whether the shared date is an override.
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
    names = {_nfc(PurePosixPath(entry["current_path"]).name) for entry in review["entries"]}
    return sorted(set(routes.renames) - names)


def write_private_json(path: Path, data: dict[str, Any]) -> None:
    """Rewrite a private report with `0600` permissions."""
    fd = os.open(path, os.O_WRONLY | os.O_TRUNC | os.O_CREAT, 0o600)
    os.fchmod(fd, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2)
        handle.write("\n")
