"""Backup/sync wrappers around `rclone` and `rsync` for the vault."""

from __future__ import annotations

import re
import socket
import sqlite3
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from pydantic import ValidationError

from scripts.core.domain.enums import FileStatus
from scripts.core.domain.schemas import (
    MountSyncTarget,
    RcloneSyncTarget,
    SshSyncTarget,
    SyncTargetConfig,
)
from scripts.core.infra import common, db

_NAS_PROBE_TIMEOUT_SECONDS = 3.0
_SYNC_TARGET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")
_RCLONE_TRANSFERRED_RE = re.compile(r"^Transferred:\s*(\d+)\s*/\s*\d+,\s*\d+%\s*$", re.MULTILINE)
_REGEX_METACHAR_RE = re.compile(r"\\.|[.^$+?{}\[\]()|]")


@dataclass
class SyncResult:
    """Outcome of syncing the vault to one backup target."""

    target: str
    executed: bool
    files_would_transfer: int
    skipped_reason: str | None
    log_path: Path
    returncode: int | None = None


class SyncSafetyError(RuntimeError):
    """The protected-path exclusions cannot be prepared safely."""


def _log_path_for(target: str) -> Path:
    """Resolve and prepare the log file path for a sync target."""
    path = common.report_path("sync_logs", f"{target}.log")
    common.ensure_parent_dir(path)
    return path


def _write_log(log_path: Path, content: str) -> None:
    """Write text to a log file, replacing any previous run's output."""
    log_path.write_text(content, encoding="utf-8")


def _skip(target: str, reason: str) -> SyncResult:
    """Build a skipped `SyncResult` and log the reason."""
    log_path = _log_path_for(target)
    _write_log(log_path, f"skipped: {reason}\n")
    return SyncResult(target=target, executed=False, files_would_transfer=0, skipped_reason=reason, log_path=log_path)


def _tcp_reachable(host: str, port: int, timeout: float = _NAS_PROBE_TIMEOUT_SECONDS) -> bool:
    """Best-effort TCP reachability probe."""
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _rclone_glob_from_regex(pattern: str) -> str:
    """Best-effort, lossy conversion of a `rules.yaml` regex into an rclone glob."""
    stripped = pattern.strip()
    anchored_start = stripped.startswith("^")
    anchored_end = stripped.endswith("$") and not stripped.endswith("\\$")
    body = stripped[1:] if anchored_start else stripped
    body = body[:-1] if anchored_end else body

    def _unescape_or_wildcard(match: re.Match[str]) -> str:
        token = match.group(0)
        return token[1] if token.startswith("\\") and len(token) == 2 else "*"

    glob = _REGEX_METACHAR_RE.sub(_unescape_or_wildcard, body)
    glob = re.sub(r"\*+", "*", glob) or "*"
    if not anchored_start and not glob.startswith("*"):
        glob = f"**{glob}"
    if not anchored_end and not glob.endswith("*"):
        glob = f"{glob}**"
    return glob


def _parse_rclone_transferred(output: str) -> int:
    """Parse transferred count from rclone's summary output."""
    matches = _RCLONE_TRANSFERRED_RE.findall(output)
    return int(matches[-1]) if matches else 0


def _parse_rsync_transferred(output: str) -> int:
    """Parse would-transfer count from `rsync -av` output."""
    lines = output.splitlines()
    try:
        start = lines.index("sending incremental file list") + 1
    except ValueError:
        return 0
    count = 0
    for line in lines[start:]:
        if not line.strip():
            break
        count += 1
    return count


def _protected_path_filters(config: dict, security_flags: list[str]) -> list[str]:
    """Read protected destinations from the existing database without creating one."""
    if not security_flags:
        return []
    if not all(isinstance(flag, str) and flag for flag in security_flags):
        raise SyncSafetyError("Configured protected flags must be non-empty strings.")

    db_path = common.get_db_path(config)
    try:
        rows = db.list_protected_destinations(db_path, security_flags)
    except sqlite3.Error as exc:
        raise SyncSafetyError(f"Cannot read protected destinations from {db_path}: {exc}") from exc

    filters: set[str] = set()
    for folder, name, status in rows:
        if not folder or not name:
            if status in (FileStatus.PLANNED.value, FileStatus.APPLIED.value):
                raise SyncSafetyError("A protected planned or applied record has no complete destination.")
            continue
        path = PurePosixPath(folder)
        if (
            path.is_absolute()
            or ".." in path.parts
            or name in (".", "..")
            or "/" in name
            or any(char in folder + name for char in "\r\n")
            or name[-1].isspace()
        ):
            raise SyncSafetyError("A protected record has an invalid or unsupported destination.")
        destination = str(path / name)
        escaped = "".join(f"\\{char}" if char in r"\*?[]{}" else char for char in destination)
        filters.update((f"/{escaped}", f"/{escaped}/**"))
    return sorted(filters)


def _run_sync_command(target: str, cmd: list[str], execute: bool) -> SyncResult:
    """Run a sync command, log output, and parse transfer count."""
    log_path = _log_path_for(target)
    try:
        completed = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        reason = f"{cmd[0]} binary not found"
        _write_log(log_path, f"skipped: {reason}\ncommand: {' '.join(cmd)}\n")
        return SyncResult(
            target=target, executed=False, files_would_transfer=0, skipped_reason=reason, log_path=log_path
        )

    output = completed.stdout + completed.stderr
    _write_log(log_path, f"command: {' '.join(cmd)}\nreturn_code: {completed.returncode}\n\n{output}")
    parser = _parse_rclone_transferred if cmd[0] == "rclone" else _parse_rsync_transferred
    return SyncResult(
        target=target,
        executed=execute,
        files_would_transfer=parser(output),
        skipped_reason=None,
        log_path=log_path,
        returncode=completed.returncode,
    )


def _parse_sync_target(target: str, cfg: dict) -> SyncTargetConfig | SyncResult:
    """Validate a raw `sync_targets.<name>` dict into a discriminated target model."""
    if "include_in_all" in cfg and not isinstance(cfg["include_in_all"], bool):
        return _skip(target, f"sync_targets.{target}.include_in_all must be true or false")
    if "source_path" in cfg and not isinstance(cfg["source_path"], str):
        return _skip(target, f"sync_targets.{target}.source_path must be a string")
    if "ignore_case" in cfg and not isinstance(cfg["ignore_case"], bool):
        return _skip(target, f"sync_targets.{target}.ignore_case must be true or false")
    exclude_rules = cfg.get("exclude_rules", [])
    if not isinstance(exclude_rules, list) or not all(isinstance(rule, str) for rule in exclude_rules):
        raise SyncSafetyError(f"sync_targets.{target}.exclude_rules must be a list of strings.")

    if "rclone_remote" in cfg or "source_path" in cfg:
        kind = "rclone"
        required_keys = ("rclone_remote", "target_root")
    elif "mount_path" in cfg:
        kind = "mount"
        required_keys = ("mount_path", "target_root")
    elif any(key in cfg for key in ("host", "port", "user", "remote_path")):
        kind = "ssh"
        required_keys = ("host", "port", "user", "remote_path")
    else:
        return _skip(target, f"sync_targets.{target} has no supported target configuration")

    for key in required_keys:
        if key not in cfg:
            return _skip(target, f"sync_targets.{target} is missing required key {key!r}")
        if key != "port" and (not isinstance(cfg[key], str) or not cfg[key].strip()):
            return _skip(target, f"sync_targets.{target}.{key} must be a non-empty string")

    raw = {**cfg, "kind": kind, "exclude_rules": exclude_rules}
    try:
        match kind:
            case "rclone":
                return RcloneSyncTarget.model_validate(raw)
            case "mount":
                return MountSyncTarget.model_validate(raw)
            case "ssh":
                if isinstance(raw.get("port"), bool):
                    return _skip(target, f"sync_targets.{target}.port must be an integer")
                return SshSyncTarget.model_validate(raw)
    except ValidationError as exc:
        if kind == "ssh":
            return _skip(target, f"sync_targets.{target}.port must be an integer")
        return _skip(target, f"sync_targets.{target} has invalid configuration: {exc}")


def _build_rclone_excludes(config: dict, exclude_rules: list[str]) -> list[str]:
    """Expand configured rule names and protected DB paths into rclone globs."""
    rules = common.load_rules()
    rule_lists: list[str] = []
    for key in exclude_rules:
        patterns = rules.get(key, [] if key == "never_send_to_llm" else None)
        if not isinstance(patterns, list) or not all(isinstance(pattern, str) for pattern in patterns):
            raise SyncSafetyError(f"rules.yaml {key} must be a list of strings.")
        rule_lists.extend(patterns)
    filters = _protected_path_filters(config, exclude_rules)
    seen = set(filters)
    for pattern in rule_lists:
        converted = _rclone_glob_from_regex(pattern)
        if "\n" in converted or "\r" in converted:
            raise SyncSafetyError("A configured rclone exclusion contains a line break.")
        if converted not in seen:
            filters.append(converted)
            seen.add(converted)
    return filters


def _sync_rclone(config: dict, vault_root: Path, target: str, spec: RcloneSyncTarget, execute: bool) -> SyncResult:
    """Execute or dry-run an rclone sync target."""
    source = vault_root
    if spec.source_path is not None:
        source = Path(spec.source_path).expanduser()
        if not source.is_absolute():
            return _skip(target, f"sync_targets.{target}.source_path must be an absolute path")
        if not source.is_dir():
            return _skip(target, f"sync target source directory is unavailable: {source}")
        try:
            if next(source.iterdir(), None) is None:
                return _skip(target, f"sync target source directory is empty: {source}")
        except OSError as exc:
            return _skip(target, f"cannot read sync target source directory {source}: {exc}")

    dest = f"{spec.rclone_remote}:{spec.target_root}"
    cmd = ["rclone", "sync", str(source), dest]
    if spec.ignore_case:
        cmd.append("--ignore-case")
    cmd.extend(common.rclone_password_args(config))
    if not execute:
        cmd.append("--dry-run")
    if spec.exclude_rules:
        filters = _build_rclone_excludes(config, spec.exclude_rules)
        with tempfile.TemporaryDirectory(prefix="vault-sync-") as tmp_dir:
            exclude_file = Path(tmp_dir) / "exclude.txt"
            exclude_file.write_text("".join(f"{pattern}\n" for pattern in filters), encoding="utf-8")
            cmd.extend(["--exclude-from", str(exclude_file)])
            return _run_sync_command(target, cmd, execute)
    return _run_sync_command(target, cmd, execute)


def _sync_mount(vault_root: Path, target: str, spec: MountSyncTarget, execute: bool) -> SyncResult:
    """Execute or dry-run a mounted-filesystem rsync target."""
    mount_path = Path(spec.mount_path).expanduser()
    if not mount_path.is_dir():
        return _skip(target, "configured sync disk is not mounted")
    target_root = PurePosixPath(spec.target_root)
    if target_root.is_absolute() or ".." in target_root.parts or not target_root.parts:
        return _skip(target, f"sync_targets.{target}.target_root must be a relative path")
    dest = mount_path.joinpath(*target_root.parts)
    cmd = ["rsync", "-av", "--checksum", "--no-perms"]
    if not execute:
        cmd.append("--dry-run")
    cmd.extend([f"{vault_root}/", f"{dest}/"])
    return _run_sync_command(target, cmd, execute)


def _sync_ssh(vault_root: Path, target: str, spec: SshSyncTarget, execute: bool) -> SyncResult:
    """Execute or dry-run an SSH rsync target."""
    if not _tcp_reachable(spec.host, spec.port):
        return _skip(target, "configured sync host is unreachable")
    cmd = ["rsync", "-av", "-e", "ssh"]
    if not execute:
        cmd.append("--dry-run")
    cmd.extend([f"{vault_root}/", f"{spec.user}@{spec.host}:{spec.remote_path}"])
    return _run_sync_command(target, cmd, execute)


def sync_target(config: common.VaultConfigInput, target: str, execute: bool = False) -> SyncResult:
    """Sync (or dry-run) one target configured in `config.local.yaml`.

    Args:
        config: Parsed `VaultConfig` or `config.local.yaml` mapping.
        target: A key under `sync_targets`.
        execute: Perform a real transfer when True; otherwise dry-run.

    Returns:
        The outcome of the sync attempt.

    Raises:
        ValueError: If `target` is not a safe configuration key.
    """
    if not isinstance(target, str) or not _SYNC_TARGET_NAME_RE.fullmatch(target):
        raise ValueError(f"Invalid sync target name {target!r}")

    cfg_map = common.ensure_config_dict(config)
    vault_root = common.get_vault_root(cfg_map)
    sync_targets_cfg = cfg_map.get("sync_targets") or {}
    if not isinstance(sync_targets_cfg, dict):
        return _skip(target, "sync_targets must be a mapping in config.local.yaml")
    cfg = sync_targets_cfg.get(target)
    if cfg is None:
        return _skip(target, f"sync_targets.{target} is not configured in config.local.yaml")
    if not isinstance(cfg, dict):
        return _skip(target, f"sync_targets.{target} must be a mapping")

    parsed = _parse_sync_target(target, cfg)
    if isinstance(parsed, SyncResult):
        return parsed

    match parsed:
        case RcloneSyncTarget():
            return _sync_rclone(cfg_map, vault_root, target, parsed, execute)
        case MountSyncTarget():
            return _sync_mount(vault_root, target, parsed, execute)
        case SshSyncTarget():
            return _sync_ssh(vault_root, target, parsed, execute)


def sync_all(
    config: common.VaultConfigInput, targets: list[str] | None = None, execute: bool = False
) -> list[SyncResult]:
    """Sync (or dry-run) the vault to several backup targets in order.

    Args:
        config: Parsed `VaultConfig` or `config.local.yaml` mapping.
        targets: Target names to sync; defaults to all targets included in `all`.
        execute: Perform real transfers when True; otherwise dry-run.

    Returns:
        One `SyncResult` per requested target, in order.
    """
    cfg_map = common.ensure_config_dict(config)
    sync_targets_cfg = cfg_map.get("sync_targets") or {}
    if targets is None:
        if not isinstance(sync_targets_cfg, dict):
            return []
        selected = [
            name
            for name, cfg in sync_targets_cfg.items()
            if not isinstance(cfg, dict) or cfg.get("include_in_all", "source_path" not in cfg) is not False
        ]
    else:
        selected = targets
    return [sync_target(cfg_map, target, execute=execute) for target in selected]
