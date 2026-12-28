"""Backup/sync wrappers around `rclone` and `rsync` for the vault.

Every target defaults to a dry-run; a real network transfer or disk write
only happens when the caller passes `execute=True`. `ext250` and `nas` are
probed for availability before anything runs and are reported as a skip -
never an exception - when the disk is unplugged or the host is unreachable.
A missing `rclone`/`rsync` binary is treated the same way, so an optional
external tool being absent never crashes `./bin/vault sync`.
"""

from __future__ import annotations

import re
import socket
import sqlite3
import subprocess
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from scripts.core import common

_NAS_PROBE_TIMEOUT_SECONDS = 3.0
_SYNC_TARGET_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")

_RCLONE_TRANSFERRED_RE = re.compile(r"^Transferred:\s*(\d+)\s*/\s*\d+,\s*\d+%\s*$", re.MULTILINE)
_REGEX_METACHAR_RE = re.compile(r"\\.|[.^$+?{}\[\]()|]")


@dataclass
class SyncResult:
    """Outcome of syncing the vault to one backup target.

    Attributes:
        target: Configured sync target name.
        executed: True if a real transfer ran; False for a dry-run or a skip.
        files_would_transfer: Best-effort count parsed from the tool's own
            summary output. 0 if parsing failed or the sync was skipped.
        skipped_reason: Why the sync did not run at all (missing mount,
            unreachable host, missing binary), or None if the underlying
            command ran (as a dry-run or for real).
        log_path: Path to the log file with the command's full output, or
            the skip reason if nothing ran.
        returncode: Process return code, or None when no command ran.
    """

    target: str
    executed: bool
    files_would_transfer: int
    skipped_reason: str | None
    log_path: Path
    returncode: int | None = None


class SyncSafetyError(RuntimeError):
    """The protected-path exclusions cannot be prepared safely."""


def _log_path_for(target: str) -> Path:
    """Resolve and prepare the log file path for a sync target.

    Args:
        target: Sync target name.

    Returns:
        Path to `reports/sync_logs/<target>.log` under the repo root, with
        its parent directory already created.
    """
    path = common.report_path("sync_logs", f"{target}.log")
    common.ensure_parent_dir(path)
    return path


def _write_log(log_path: Path, content: str) -> None:
    """Write text to a log file, replacing any previous run's output.

    Args:
        log_path: Destination file.
        content: Text to write.
    """
    log_path.write_text(content, encoding="utf-8")


def _skip(target: str, reason: str) -> SyncResult:
    """Build a skipped `SyncResult` and log the reason, without running anything.

    Args:
        target: Sync target name.
        reason: Human-readable skip reason.

    Returns:
        A `SyncResult` with `executed=False` and `files_would_transfer=0`.
    """
    log_path = _log_path_for(target)
    _write_log(log_path, f"skipped: {reason}\n")
    return SyncResult(target=target, executed=False, files_would_transfer=0, skipped_reason=reason, log_path=log_path)


def _tcp_reachable(host: str, port: int, timeout: float = _NAS_PROBE_TIMEOUT_SECONDS) -> bool:
    """Best-effort TCP reachability probe.

    Args:
        host: Hostname or IP address to probe.
        port: TCP port to connect to.
        timeout: Socket connect timeout, in seconds.

    Returns:
        True if a TCP connection was established, False on refusal, timeout,
        DNS failure, or any other socket error.
    """
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def _rclone_glob_from_regex(pattern: str) -> str:
    """Best-effort, lossy conversion of a `rules.yaml` regex into an rclone glob.

    rclone `--exclude` patterns are shell-style globs (`*`, `**`, `?`), not
    regexes, so this is not a full regex-to-glob translator: backslash-escaped
    literals (e.g. `\\.`) are unescaped, every other regex metacharacter
    (`.`, `+`, `?`, character classes, groups, alternation) collapses to a
    single `*` wildcard, and `^`/`$` anchors are preserved as the absence of
    a leading/trailing wildcard rather than translated. An unanchored end is
    wrapped in `**` so the glob matches at any path depth - for a
    `never_sync_to_onedrive` pattern, excluding too much is safer than
    excluding too little.

    Args:
        pattern: A regex string from `never_sync_to_onedrive`.

    Returns:
        An rclone `--exclude` glob pattern.
    """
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
    """Best-effort parse of the files-transferred count from rclone's summary.

    Args:
        output: Combined stdout/stderr from an `rclone sync` run.

    Returns:
        The parsed count, or 0 if the summary line was not found.
    """
    matches = _RCLONE_TRANSFERRED_RE.findall(output)
    return int(matches[-1]) if matches else 0


def _parse_rsync_transferred(output: str) -> int:
    """Best-effort parse of the would-transfer file count from `rsync -av` output.

    Plain `-av` output has no explicit transferred-file count, so this counts
    the file-list lines rsync prints between its "sending incremental file
    list" header and the following blank line.

    Args:
        output: Combined stdout/stderr from an `rsync -av` run.

    Returns:
        The parsed count, or 0 if the header line was not found.
    """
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
    """Read protected destinations from the existing database without creating one.

    Args:
        config: Parsed local configuration.
        security_flags: Database security flags that should be excluded.

    Returns:
        Rooted rclone exclusions for protected files and directory contents.

    Raises:
        SyncSafetyError: If the database or a required destination is invalid.
    """
    if not security_flags:
        return []
    if not all(isinstance(flag, str) and flag for flag in security_flags):
        raise SyncSafetyError("Configured protected flags must be non-empty strings.")

    db_path = common.get_db_path(config)
    try:
        with closing(sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True)) as conn:
            placeholders = ", ".join("?" for _ in security_flags)
            rows = conn.execute(
                "SELECT target_rel_path, target_file_name, status FROM files "
                f"WHERE security_flag IN ({placeholders})",
                tuple(security_flags),
            ).fetchall()
    except sqlite3.Error as exc:
        raise SyncSafetyError(f"Cannot read protected destinations from {db_path}: {exc}") from exc

    filters: set[str] = set()
    for folder, name, status in rows:
        if not folder or not name:
            if status in ("planned", "applied"):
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
    """Run a sync command, log its output, and parse a best-effort transfer count.

    A missing `rclone`/`rsync` binary is reported as a skip rather than
    raised, so an optional external tool being absent never crashes the
    whole sync command.

    Args:
        target: Sync target name.
        cmd: Full command to run, e.g. `["rclone", "sync", ...]` or
            `["rsync", "-av", ...]`.
        execute: Whether this was a real transfer rather than a dry-run.

    Returns:
        The outcome of running `cmd`, or a skip if its binary is missing.
    """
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


def sync_target(config: dict, target: str, execute: bool = False) -> SyncResult:
    """Sync (or dry-run) one target configured in `config.local.yaml`.

    The configured keys select an rclone, mounted-filesystem rsync, or SSH
    rsync target. Rclone targets may override the source with `source_path`.
    Every target defaults to a dry-run. Mounted disks and the NAS are probed
    before rsync and skipped when unavailable.

    Args:
        config: Parsed `config.local.yaml` mapping.
        target: A key under `sync_targets`.
        execute: If True, perform a real transfer; otherwise pass
            `--dry-run` to the underlying tool.

    Returns:
        The outcome of the sync attempt. A `config.local.yaml` with no
        `sync_targets` section, or no entry for this particular target, is
        reported as a skip rather than raised - the same soft-failure
        treatment as an unmounted disk or an unreachable host.

    Raises:
        ValueError: If `target` is not a safe configuration key.
    """
    if not isinstance(target, str) or not _SYNC_TARGET_NAME_RE.fullmatch(target):
        raise ValueError(f"Invalid sync target name {target!r}")

    vault_root = common.get_vault_root(config)
    sync_targets_cfg = config.get("sync_targets") or {}
    if not isinstance(sync_targets_cfg, dict):
        return _skip(target, "sync_targets must be a mapping in config.local.yaml")
    cfg = sync_targets_cfg.get(target)
    if cfg is None:
        return _skip(target, f"sync_targets.{target} is not configured in config.local.yaml")
    if not isinstance(cfg, dict):
        return _skip(target, f"sync_targets.{target} must be a mapping")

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
        required_keys = ("rclone_remote", "target_root")
    elif "mount_path" in cfg:
        required_keys = ("mount_path", "target_root")
    elif any(key in cfg for key in ("host", "port", "user", "remote_path")):
        required_keys = ("host", "port", "user", "remote_path")
    else:
        return _skip(target, f"sync_targets.{target} has no supported target configuration")

    for key in required_keys:
        if key not in cfg:
            return _skip(target, f"sync_targets.{target} is missing required key {key!r}")
        if key != "port" and (not isinstance(cfg[key], str) or not cfg[key].strip()):
            return _skip(target, f"sync_targets.{target}.{key} must be a non-empty string")
    return _sync_target_unchecked(config, vault_root, sync_targets_cfg, target, execute)


def _sync_target_unchecked(
    config: dict, vault_root: Path, sync_targets_cfg: dict, target: str, execute: bool
) -> SyncResult:
    """Dispatch to the configured transfer backend, assuming keys are present.

    Required keys under `sync_targets_cfg[target]` have already been checked.

    Args:
        config: Parsed `config.local.yaml` mapping.
        vault_root: Resolved vault root directory.
        sync_targets_cfg: `config["sync_targets"]`, already known to exist.
        target: A validated key under `sync_targets`.
        execute: If True, perform a real transfer; otherwise dry-run.

    Returns:
        The outcome of the sync attempt.
    """
    cfg = sync_targets_cfg[target]
    if "rclone_remote" in cfg:
        source = vault_root
        if "source_path" in cfg:
            source = Path(cfg["source_path"]).expanduser()
            if not source.is_absolute():
                return _skip(target, f"sync_targets.{target}.source_path must be an absolute path")
            if not source.is_dir():
                return _skip(target, f"sync target source directory is unavailable: {source}")
            try:
                if next(source.iterdir(), None) is None:
                    return _skip(target, f"sync target source directory is empty: {source}")
            except OSError as exc:
                return _skip(target, f"cannot read sync target source directory {source}: {exc}")

        dest = f"{cfg['rclone_remote']}:{cfg['target_root']}"
        cmd = ["rclone", "sync", str(source), dest]
        if cfg.get("ignore_case"):
            cmd.append("--ignore-case")
        cmd.extend(common.rclone_password_args(config))
        if not execute:
            cmd.append("--dry-run")
        exclude_rules = cfg.get("exclude_rules", [])
        if exclude_rules:
            rules = common.load_rules()
            rule_lists = []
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
            with tempfile.TemporaryDirectory(prefix="vault-sync-") as tmp_dir:
                exclude_file = Path(tmp_dir) / "exclude.txt"
                exclude_file.write_text("".join(f"{pattern}\n" for pattern in filters), encoding="utf-8")
                cmd.extend(["--exclude-from", str(exclude_file)])
                return _run_sync_command(target, cmd, execute)
        return _run_sync_command(target, cmd, execute)

    if "mount_path" in cfg:
        mount_path = Path(cfg["mount_path"]).expanduser()
        if not mount_path.is_dir():
            return _skip(target, "configured sync disk is not mounted")
        target_root = PurePosixPath(cfg["target_root"])
        if target_root.is_absolute() or ".." in target_root.parts or not target_root.parts:
            return _skip(target, f"sync_targets.{target}.target_root must be a relative path")
        dest = mount_path.joinpath(*target_root.parts)
        cmd = ["rsync", "-av", "--checksum", "--no-perms"]
        if not execute:
            cmd.append("--dry-run")
        cmd.extend([f"{vault_root}/", f"{dest}/"])
        return _run_sync_command(target, cmd, execute)

    if all(key in cfg for key in ("host", "port", "user", "remote_path")):
        try:
            port = int(cfg["port"])
        except (TypeError, ValueError):
            return _skip(target, f"sync_targets.{target}.port must be an integer")
        if not _tcp_reachable(cfg["host"], port):
            return _skip(target, "configured sync host is unreachable")
        cmd = ["rsync", "-av", "-e", "ssh"]
        if not execute:
            cmd.append("--dry-run")
        cmd.extend([f"{vault_root}/", f"{cfg['user']}@{cfg['host']}:{cfg['remote_path']}"])
        return _run_sync_command(target, cmd, execute)

    raise AssertionError(f"unreachable: sync target {target!r} was not dispatched")


def sync_all(config: dict, targets: list[str] | None = None, execute: bool = False) -> list[SyncResult]:
    """Sync (or dry-run) the vault to several backup targets in order.

    Args:
        config: Parsed `config.local.yaml` mapping.
        targets: Configured targets to sync, in order. By default, targets with
            `source_path` are excluded unless `include_in_all` is true.
        execute: If True, perform real transfers; otherwise dry-run every
            target.

    Returns:
        One `SyncResult` per requested target, in the same order.
    """
    sync_targets_cfg = config.get("sync_targets") or {}
    if targets is None:
        if not isinstance(sync_targets_cfg, dict):
            return []
        selected = [
            name
            for name, cfg in sync_targets_cfg.items()
            if not isinstance(cfg, dict)
            or cfg.get("include_in_all", "source_path" not in cfg) is not False
        ]
    else:
        selected = targets
    return [sync_target(config, target, execute=execute) for target in selected]
