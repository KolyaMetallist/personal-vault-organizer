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
import subprocess
from dataclasses import dataclass
from pathlib import Path

from scripts.core import common

_SYNC_TARGETS: tuple[str, ...] = ("gdrive", "onedrive", "ext250", "nas")
_NAS_PROBE_TIMEOUT_SECONDS = 3.0

_RCLONE_TRANSFERRED_RE = re.compile(r"^Transferred:\s*(\d+)\s*/\s*\d+,\s*\d+%\s*$", re.MULTILINE)
_REGEX_METACHAR_RE = re.compile(r"\\.|[.^$+?{}\[\]()|]")


@dataclass
class SyncResult:
    """Outcome of syncing the vault to one backup target.

    Attributes:
        target: One of `gdrive`, `onedrive`, `ext250`, `nas`.
        executed: True if a real transfer ran; False for a dry-run or a skip.
        files_would_transfer: Best-effort count parsed from the tool's own
            summary output. 0 if parsing failed or the sync was skipped.
        skipped_reason: Why the sync did not run at all (missing mount,
            unreachable host, missing binary), or None if the underlying
            command ran (as a dry-run or for real).
        log_path: Path to the log file with the command's full output, or
            the skip reason if nothing ran.
    """

    target: str
    executed: bool
    files_would_transfer: int
    skipped_reason: str | None
    log_path: Path


def _log_path_for(target: str) -> Path:
    """Resolve and prepare the log file path for a sync target.

    Args:
        target: Sync target name.

    Returns:
        Path to `reports/sync_logs/<target>.log` under the repo root, with
        its parent directory already created.
    """
    path = common.get_repo_root() / "reports" / "sync_logs" / f"{target}.log"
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
    match = _RCLONE_TRANSFERRED_RE.search(output)
    return int(match.group(1)) if match else 0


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
    )


def sync_target(config: dict, target: str, execute: bool = False) -> SyncResult:
    """Sync (or dry-run) the vault to one backup target.

    `gdrive` and `onedrive` are mirrored with `rclone sync`; `ext250` and
    `nas` with `rsync -av`. Every branch defaults to a dry-run - a real
    transfer only happens when `execute` is True. `ext250` and `nas` are
    probed for availability first and skipped, without raising, when the
    disk is unplugged or the host is unreachable.

    Args:
        config: Parsed `config.local.yaml` mapping.
        target: One of `gdrive`, `onedrive`, `ext250`, `nas`.
        execute: If True, perform a real transfer; otherwise pass
            `--dry-run` to the underlying tool.

    Returns:
        The outcome of the sync attempt. A `config.local.yaml` with no
        `sync_targets` section, or no entry for this particular target, is
        reported as a skip rather than raised - the same soft-failure
        treatment as an unmounted disk or an unreachable host.

    Raises:
        ValueError: If `target` is not one of the four known targets.
    """
    if target not in _SYNC_TARGETS:
        raise ValueError(f"Unknown sync target {target!r}, expected one of {_SYNC_TARGETS}")

    vault_root = common.get_vault_root(config)
    sync_targets_cfg = config.get("sync_targets") or {}
    if target not in sync_targets_cfg:
        return _skip(target, f"sync_targets.{target} is not configured in config.local.yaml")

    try:
        return _sync_target_unchecked(config, vault_root, sync_targets_cfg, target, execute)
    except KeyError as exc:
        return _skip(target, f"sync_targets.{target} is missing required key {exc}")


def _sync_target_unchecked(
    config: dict, vault_root: Path, sync_targets_cfg: dict, target: str, execute: bool
) -> SyncResult:
    """Dispatch to the per-target sync logic, assuming config keys are present.

    Any missing key under `sync_targets_cfg[target]` is left to raise
    `KeyError`, which `sync_target` turns into a skip - this function does
    not need its own defensive checks.

    Args:
        config: Parsed `config.local.yaml` mapping.
        vault_root: Resolved vault root directory.
        sync_targets_cfg: `config["sync_targets"]`, already known to exist.
        target: One of `gdrive`, `onedrive`, `ext250`, `nas`.
        execute: If True, perform a real transfer; otherwise dry-run.

    Returns:
        The outcome of the sync attempt.
    """
    if target == "gdrive":
        cfg = sync_targets_cfg["gdrive"]
        dest = f"{cfg['rclone_remote']}:{cfg['target_root']}"
        cmd = ["rclone", "sync", str(vault_root), dest]
        if not execute:
            cmd.append("--dry-run")
        return _run_sync_command(target, cmd, execute)

    if target == "onedrive":
        cfg = sync_targets_cfg["onedrive"]
        dest = f"{cfg['rclone_remote']}:{cfg['target_root']}"
        cmd = ["rclone", "sync", str(vault_root), dest]
        if not execute:
            cmd.append("--dry-run")
        for pattern in common.load_rules()["never_sync_to_onedrive"]:
            cmd.extend(["--exclude", _rclone_glob_from_regex(pattern)])
        return _run_sync_command(target, cmd, execute)

    if target == "ext250":
        mount_path = Path(sync_targets_cfg["ext250"]["mount_path"]).expanduser()
        if not mount_path.exists():
            return _skip(target, "ext250 not mounted")
        dest = mount_path / "PersonalVault_v1"
        cmd = ["rsync", "-av"]
        if not execute:
            cmd.append("--dry-run")
        cmd.extend([f"{vault_root}/", f"{dest}/"])
        return _run_sync_command(target, cmd, execute)

    if target == "nas":
        cfg = sync_targets_cfg["nas"]
        if not _tcp_reachable(cfg["host"], int(cfg["port"])):
            return _skip(target, "nas unreachable")
        cmd = ["rsync", "-av", "-e", "ssh"]
        if not execute:
            cmd.append("--dry-run")
        cmd.extend([f"{vault_root}/", f"{cfg['user']}@{cfg['host']}:{cfg['remote_path']}"])
        return _run_sync_command(target, cmd, execute)

    raise AssertionError(f"unreachable: {target!r} already validated by sync_target")


def sync_all(config: dict, targets: list[str] | None = None, execute: bool = False) -> list[SyncResult]:
    """Sync (or dry-run) the vault to several backup targets in order.

    Args:
        config: Parsed `config.local.yaml` mapping.
        targets: Targets to sync, in order. Defaults to all four
            (`gdrive`, `onedrive`, `ext250`, `nas`).
        execute: If True, perform real transfers; otherwise dry-run every
            target.

    Returns:
        One `SyncResult` per requested target, in the same order.
    """
    selected = targets if targets is not None else list(_SYNC_TARGETS)
    return [sync_target(config, target, execute=execute) for target in selected]
