"""Shared, dependency-light helpers used across `scripts.core` modules.

This module centralizes configuration loading, hashing, macOS date handling,
Keychain access, disk-space checks, and pattern matching so that domain and
service modules stay focused on their own logic. YAML parsing (`PyYAML`) is
isolated to `load_yaml` / `dump_yaml`.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
from contextlib import suppress
from datetime import datetime
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from scripts.core.domain.schemas import MediaFilterConfig, MediaFilterLocalConfig, RulesConfig, VaultConfig
from scripts.core.infra import fs_safe

VaultConfigInput = VaultConfig | dict[str, Any]

try:
    import yaml

    _YAML_IMPORT_ERROR: ImportError | None = None
except ImportError as exc:  # pragma: no cover - exercised only when PyYAML is missing
    yaml = None  # type: ignore[assignment]
    _YAML_IMPORT_ERROR = exc

DEFAULT_CONFIG_REL_PATH = Path("config/config.local.yaml")
EXAMPLE_CONFIG_REL_PATH = Path("config/config.local.example.yaml")
DEFAULT_DB_REL_PATH = "_META/vault.db"

# rules.yaml/taxonomy.yaml hold the user's own classification categories and
# folder tree, which can reference real personal specifics - so, like
# config.local.yaml, they are machine-specific and git-ignored. Each ships
# with a generic, committed *.example.yaml counterpart to copy and customize.
RULES_REL_PATH = Path("config/rules.yaml")
RULES_EXAMPLE_REL_PATH = Path("config/rules.example.yaml")
TAXONOMY_REL_PATH = Path("config/taxonomy.yaml")
TAXONOMY_EXAMPLE_REL_PATH = Path("config/taxonomy.example.yaml")


class VaultConfigError(Exception):
    """Raised when configuration is missing, malformed, or incomplete."""


class InsufficientDiskSpaceError(Exception):
    """Raised by `disk_space_guard` when the target volume lacks free space."""


def _require_yaml() -> None:
    """Fail with an actionable message if PyYAML is not installed.

    Raises:
        VaultConfigError: If PyYAML could not be imported.
    """
    if yaml is None:
        raise VaultConfigError(
            "PyYAML is required but not installed. Run "
            "scripts/shortcuts/00_setup.command, or "
            "`python3 -m pip install -e .`."
        ) from _YAML_IMPORT_ERROR


def get_repo_root() -> Path:
    """Return the absolute path to the repository root.

    Returns:
        The directory containing `bin/`, `scripts/`, `config/`, etc.
    """
    return Path(__file__).resolve().parent.parent.parent.parent


def get_reports_dir(subdir: str | None = None) -> Path:
    """Return the repository `reports/` directory or a named subdirectory under it.

    Args:
        subdir: Optional category folder (e.g. `plan`, `audit`, `reviews`,
            `reconcile`, `sync_logs`).

    Returns:
        Absolute path to the requested reports directory (not yet guaranteed to exist).
    """
    base = get_repo_root() / "reports"
    return base / subdir if subdir else base


def report_path(subdir: str, filename: str) -> Path:
    """Return the path to a report file inside `reports/<subdir>/<filename>`.

    Args:
        subdir: Category folder under `reports/`.
        filename: Report file name.

    Returns:
        Full path to the report file.
    """
    return get_reports_dir(subdir) / filename


def ensure_parent_dir(path: Path) -> None:
    """Create the parent directory of `path` if it does not already exist.

    Args:
        path: File path whose parent directory should exist.
    """
    path.parent.mkdir(parents=True, exist_ok=True)


def load_yaml(path: Path) -> Any:
    """Load a YAML document without validating its schema.

    Args:
        path: Path to a YAML file.

    Returns:
        The parsed document, or an empty dict if the file is empty.

    Raises:
        VaultConfigError: If PyYAML is not installed or the document has invalid YAML syntax.
        FileNotFoundError: If `path` does not exist.
    """
    _require_yaml()
    with path.open("r", encoding="utf-8") as fh:
        try:
            data = yaml.safe_load(fh)
        except yaml.YAMLError as exc:
            raise VaultConfigError(f"Invalid YAML in {path.name}: {exc}") from exc
    return {} if data is None else data


def dump_yaml(data: dict, path: Path) -> None:
    """Write `data` to `path` as YAML, creating parent directories as needed.

    Args:
        data: Mapping to serialize.
        path: Destination file path.

    Raises:
        VaultConfigError: If PyYAML is not installed.
    """
    _require_yaml()
    ensure_parent_dir(path)
    with path.open("w", encoding="utf-8") as fh:
        yaml.safe_dump(data, fh, allow_unicode=True, sort_keys=False)


def ensure_config_dict(config: VaultConfigInput) -> dict[str, Any]:
    """Return a plain dict view for either a `VaultConfig` model or raw dict.

    Args:
        config: Typed `VaultConfig` instance or legacy configuration dict.

    Returns:
        Dictionary representation of the configuration.
    """
    if isinstance(config, VaultConfig):
        return config.model_dump(exclude_none=True)
    return config


def load_vault_config(config_path: Path | None = None) -> VaultConfig:
    """Load and validate `config/config.local.yaml` as a `VaultConfig` model.

    Args:
        config_path: Explicit path to a config file. Defaults to
            `config/config.local.yaml` under the repo root.

    Returns:
        Validated `VaultConfig` instance.

    Raises:
        VaultConfigError: If the file is missing or fails schema validation.
    """
    raw = load_config(config_path)
    try:
        return VaultConfig.model_validate(raw)
    except ValidationError as exc:
        raise VaultConfigError(f"Invalid config.local.yaml: {exc}") from exc


def load_config(config_path: Path | None = None) -> dict:
    """Load the local machine configuration.

    Args:
        config_path: Explicit path to a config file. Defaults to
            `config/config.local.yaml` under the repo root.

    Returns:
        The parsed configuration mapping.

    Raises:
        VaultConfigError: If no config file exists at the resolved path.
    """
    path = config_path or (get_repo_root() / DEFAULT_CONFIG_REL_PATH)
    if not path.exists():
        raise VaultConfigError(
            f"No config found at {path}. Run `./bin/vault init` first "
            f"(or copy {EXAMPLE_CONFIG_REL_PATH} to {DEFAULT_CONFIG_REL_PATH} and edit it)."
        )
    return load_yaml(path)


def load_rules(repo_root: Path | None = None) -> dict:
    """Load `config/rules.yaml`.

    Args:
        repo_root: Repository root override, mainly for tests.

    Returns:
        The parsed rules document (`categories`, `never_send_to_llm`,
        `never_sync_to_onedrive`).

    Raises:
        VaultConfigError: If the rules file is missing or invalid.
    """
    root = repo_root or get_repo_root()
    path = root / RULES_REL_PATH
    if not path.exists():
        raise VaultConfigError(
            f"No rules found at {path}. Copy {RULES_EXAMPLE_REL_PATH} to "
            f"{RULES_REL_PATH} and customize it for your own files."
        )
    try:
        return RulesConfig.model_validate(load_yaml(path)).model_dump(exclude_unset=True)
    except ValidationError as exc:
        raise VaultConfigError(f"Invalid rules.yaml: {exc}") from exc


def load_taxonomy(repo_root: Path | None = None) -> dict:
    """Load `config/taxonomy.yaml`.

    Args:
        repo_root: Repository root override, mainly for tests.

    Returns:
        The parsed taxonomy tree document.

    Raises:
        VaultConfigError: If no taxonomy file exists at the resolved path.
    """
    root = repo_root or get_repo_root()
    path = root / TAXONOMY_REL_PATH
    if not path.exists():
        raise VaultConfigError(
            f"No taxonomy found at {path}. Copy {TAXONOMY_EXAMPLE_REL_PATH} to "
            f"{TAXONOMY_REL_PATH} and customize it for your own files."
        )
    return load_yaml(path)


def load_media_filter(repo_root: Path | None = None, config: VaultConfigInput | None = None) -> dict:
    """Load `config/media_filter.yaml`, plus private keep exceptions.

    `config.local.yaml` may list `media_filter_local.keep_path_patterns`:
    extra regexes appended to `keep_exceptions.path_patterns`, so real
    personal paths never have to be written to the tracked filter file.

    Args:
        repo_root: Repository root override, mainly for tests.
        config: Parsed `config.local.yaml` mapping, if local exceptions apply.

    Returns:
        The parsed media-filter heuristics document.

    Raises:
        VaultConfigError: If the media-filter document or local keep patterns are invalid.
    """
    root = repo_root or get_repo_root()
    try:
        media_filter = MediaFilterConfig.model_validate(load_yaml(root / "config" / "media_filter.yaml")).model_dump(
            exclude_unset=True
        )
    except ValidationError as exc:
        raise VaultConfigError(f"Invalid media_filter.yaml: {exc}") from exc
    cfg = ensure_config_dict(config) if config is not None else {}
    raw_local = cfg.get("media_filter_local") or {}
    if not isinstance(raw_local, dict):
        raise VaultConfigError("media_filter_local must be a mapping")
    try:
        parsed_local = MediaFilterLocalConfig.model_validate(
            {**raw_local, "keep_path_patterns": raw_local.get("keep_path_patterns") or []}
        )
    except ValidationError as exc:
        raise VaultConfigError(f"Invalid media_filter_local.keep_path_patterns: {exc}") from exc
    if parsed_local.keep_path_patterns:
        keep_exceptions = media_filter.setdefault("keep_exceptions", {})
        keep_exceptions["path_patterns"] = [
            *keep_exceptions.get("path_patterns", []),
            *parsed_local.keep_path_patterns,
        ]
    return media_filter


def get_vault_root(config: VaultConfigInput) -> Path:
    """Resolve the vault root directory from configuration.

    Args:
        config: Parsed `VaultConfig` or `config.local.yaml` mapping.

    Returns:
        Absolute, expanded path to the vault root.

    Raises:
        VaultConfigError: If `vault_root` is missing from `config`.
    """
    raw = ensure_config_dict(config).get("vault_root")
    if not raw:
        raise VaultConfigError("config.local.yaml is missing the required key 'vault_root'.")
    return Path(raw).expanduser().resolve()


def get_db_path(config: VaultConfigInput) -> Path:
    """Resolve the SQLite database path from configuration.

    Args:
        config: Parsed `VaultConfig` or `config.local.yaml` mapping.

    Returns:
        Absolute path to the index under the vault root.

    Raises:
        VaultConfigError: If the database path escapes the vault or is unsafe.
    """
    try:
        db_rel = fs_safe.validate_relative_path(
            ensure_config_dict(config).get("db_path", DEFAULT_DB_REL_PATH), label="db_path"
        )
        path = get_vault_root(config) / db_rel
        with suppress(FileNotFoundError):
            fs_safe.stat_regular_file_no_symlink(path)
    except (fs_safe.UnsafePathError, OSError) as exc:
        raise VaultConfigError(f"Unsafe db_path: {exc}") from exc
    return path


def hash_file_both(path: Path, chunk_size: int = 1 << 20) -> tuple[str, str]:
    """Compute SHA-256 and MD5 digests of a file in a single read pass.

    Args:
        path: File to hash.
        chunk_size: Bytes read per iteration.

    Returns:
        A `(sha256_hex, md5_hex)` tuple.
    """
    sha256 = hashlib.sha256()
    md5 = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            sha256.update(chunk)
            md5.update(chunk)
    return sha256.hexdigest(), md5.hexdigest()


def dir_size(path: Path) -> int:
    """Sum the sizes of every regular file nested under `path`.

    Symlinks are never followed, so a bundle folder's reported size can
    never be inflated by a link pointing outside itself.

    Args:
        path: Directory to measure (e.g. the root of an `.asice` bundle).

    Returns:
        Total size in bytes of every regular file found; an entry that
        cannot be stat-ed is silently skipped rather than failing the sum.
    """
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path, followlinks=False):
        for name in filenames:
            file_path = Path(dirpath) / name
            if file_path.is_symlink():
                continue
            try:
                total += file_path.stat().st_size
            except OSError:
                continue
    return total


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    """Compute the SHA-256 digest of a file.

    Args:
        path: File to hash.
        chunk_size: Bytes read per iteration.

    Returns:
        Hex-encoded SHA-256 digest.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def md5_file(path: Path, chunk_size: int = 1 << 20) -> str:
    """Compute the MD5 digest of a file (used to match Google Drive's md5Checksum).

    Args:
        path: File to hash.
        chunk_size: Bytes read per iteration.

    Returns:
        Hex-encoded MD5 digest.
    """
    digest = hashlib.md5()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(chunk_size), b""):
            digest.update(chunk)
    return digest.hexdigest()


def get_orig_dates(path: Path) -> tuple[str, str]:
    """Read a file's original creation and modification timestamps.

    Falls back to `st_mtime` for creation time on platforms without
    `st_birthtime`.

    Args:
        path: File to inspect.

    Returns:
        A `(created_at_orig, modified_at_orig)` tuple of ISO 8601 strings.
    """
    st = path.stat()
    birthtime = getattr(st, "st_birthtime", None)
    created = datetime.fromtimestamp(birthtime if birthtime is not None else st.st_mtime).isoformat()
    modified = datetime.fromtimestamp(st.st_mtime).isoformat()
    return created, modified


_SETFILE_DATE_FORMAT = "%m/%d/%Y %H:%M:%S"


def set_birthtime(path: Path, when: datetime) -> bool:
    """Best-effort: set a file's creation date (`st_birthtime`) via `SetFile -d`.

    There is no standard-library way to set `st_birthtime` on macOS, so this
    shells out to the Xcode command line tools' `SetFile`, which may not be
    installed.

    Args:
        path: File or directory to update.
        when: Creation timestamp; an aware value is converted to local time.

    Returns:
        True if `SetFile` ran successfully; False if it is unavailable or failed.
    """
    local = when.astimezone() if when.tzinfo else when
    try:
        result = subprocess.run(
            ["SetFile", "-d", local.strftime(_SETFILE_DATE_FORMAT), str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def set_file_times(path: Path, when: datetime) -> bool:
    """Set both modification and creation dates of `path` to `when`.

    Used for files generated locally from remote content (e.g. a Google Doc
    exported to `.docx`), which otherwise carry the export time instead of the
    document's real date.

    Args:
        path: File to update.
        when: Timestamp to apply; a naive value is treated as local time.

    Returns:
        True if the creation date was set as well; False if only the
        modification time could be set (`SetFile` unavailable).
    """
    timestamp = when.timestamp()
    os.utime(path, (timestamp, timestamp))
    return set_birthtime(path, when)


def read_keychain_secret(service_name: str) -> str | None:
    """Read a secret from the macOS Keychain.

    Never logs or returns partial output on failure; callers must not print
    the returned value.

    Args:
        service_name: The `-s` service name used when the secret was stored
            (e.g. `DIAL_API_KEY`).

    Returns:
        The secret value, or None if it is not present or Keychain access
        failed for any reason.
    """
    try:
        result = subprocess.run(
            ["security", "find-generic-password", "-s", service_name, "-w"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    secret = result.stdout.strip()
    return secret or None


_KEYCHAIN_NAME_RE = re.compile(r"[A-Za-z0-9._-]+")


def rclone_password_args(config: VaultConfigInput) -> list[str]:
    """Build rclone flags that read an encrypted rclone.conf password from the Keychain.

    rclone runs `security find-generic-password` itself, so the password never
    passes through this process or the shell environment.

    Args:
        config: Loaded configuration; reads the optional `rclone` section with
            `password_keychain_service` and `password_keychain_account`.

    Returns:
        `["--password-command", "<security ...>"]`, or an empty list when no
        Keychain service is configured (unencrypted config or
        `RCLONE_PASSWORD_COMMAND` set in the environment).

    Raises:
        VaultConfigError: If a Keychain name contains characters other than
            letters, digits, `.`, `_` or `-`.
    """
    rclone_cfg = ensure_config_dict(config).get("rclone") or {}
    service = rclone_cfg.get("password_keychain_service")
    if not service:
        return []
    account = rclone_cfg.get("password_keychain_account")
    for value in (service, account):
        if value is not None and not (isinstance(value, str) and _KEYCHAIN_NAME_RE.fullmatch(value)):
            raise VaultConfigError(
                "rclone.password_keychain_service and password_keychain_account may only contain "
                "letters, digits, '.', '_' and '-'."
            )
    command = ["security", "find-generic-password", "-s", service, "-w"]
    if account:
        command[2:2] = ["-a", account]
    return ["--password-command", " ".join(command)]


def disk_space_guard(target_path: Path, required_bytes: int, *, label: str = "") -> None:
    """Ensure a volume has enough free space before a write-heavy operation.

    Args:
        target_path: Path on the volume to check (need not exist yet).
        required_bytes: Minimum number of free bytes required.
        label: Optional human-readable description of the operation, used
            only in the error message.

    Raises:
        InsufficientDiskSpaceError: If free space is below `required_bytes`.
    """
    probe = target_path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    usage = shutil.disk_usage(probe)
    if usage.free < required_bytes:
        suffix = f" for {label}" if label else ""
        raise InsufficientDiskSpaceError(
            f"Not enough free space{suffix}: need {required_bytes / 1e9:.2f} GB, "
            f"have {usage.free / 1e9:.2f} GB free at {probe}."
        )


def is_same_volume(path_a: Path, path_b: Path) -> bool:
    """Check whether two paths live on the same filesystem volume.

    Args:
        path_a: First path (need not exist).
        path_b: Second path (need not exist).

    Returns:
        True if both paths resolve to the same device ID.
    """
    probe_a = path_a if path_a.exists() else path_a.parent
    probe_b = path_b if path_b.exists() else path_b.parent
    return probe_a.stat().st_dev == probe_b.stat().st_dev


def match_any_pattern(patterns: list[str], text: str) -> bool:
    """Check whether any regex in `patterns` matches `text`.

    Args:
        patterns: Regular expressions, matched case-insensitively with
            `re.search` (not anchored).
        text: Text to test, typically a POSIX-style source path.

    Returns:
        True if at least one pattern matches.
    """
    return any(re.search(pattern, text, re.IGNORECASE) for pattern in patterns)
