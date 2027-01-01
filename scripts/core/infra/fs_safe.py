"""Shared safe filesystem, path-validation, Unicode, and private-JSON helpers."""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import stat
import sys
import unicodedata
from contextlib import suppress
from pathlib import Path, PurePosixPath
from typing import Any


class UnsafePathError(ValueError):
    """Raised when a relative path, name component, or vault target fails safety checks."""


def nfc(value: str) -> str:
    """Normalize text to Unicode NFC so macOS NFD paths match NFC YAML/index keys.

    Args:
        value: Raw string path or file name.

    Returns:
        NFC-normalized string.
    """
    return unicodedata.normalize("NFC", value)


def validate_relative_path(
    value: object,
    *,
    label: str = "path",
    reject_backslashes: bool = True,
    reject_hidden_or_reserved: bool = False,
    reserved_top_dirs: frozenset[str] = frozenset(),
) -> Path:
    """Validate a non-empty relative path without traversal or absolute segments.

    Args:
        value: Untrusted path string from a report or CLI argument.
        label: Context label included in error messages.
        reject_backslashes: When True, reject backslash separators outright.
        reject_hidden_or_reserved: When True, reject segments starting with `.` or `_`.
        reserved_top_dirs: Optional top-level directory names to disallow.

    Returns:
        Validated relative `Path`.

    Raises:
        UnsafePathError: If the value fails any safety check.
    """
    if not isinstance(value, str) or not value or "\x00" in value or (reject_backslashes and "\\" in value):
        raise UnsafePathError(f"Invalid relative path in {label}")
    normalized = value.replace("\\", "/") if not reject_backslashes else value
    parts = normalized.split("/")
    posix = PurePosixPath(normalized)
    if (
        not posix.parts
        or posix.is_absolute()
        or any(part in ("", ".", "..") for part in parts)
        or (reject_hidden_or_reserved and any(part.startswith((".", "_")) for part in posix.parts))
        or (reserved_top_dirs and posix.parts[0] in reserved_top_dirs)
    ):
        raise UnsafePathError(f"Unsafe relative path in {label}: {value}")
    return Path(*posix.parts)


def validate_name_component(value: object, *, label: str = "name") -> str:
    """Validate a single safe file or directory name component.

    Args:
        value: Untrusted name value from a review manifest.
        label: Context label included in error messages.

    Returns:
        Validated name string.

    Raises:
        UnsafePathError: If the value is empty, contains separators, or control chars.
    """
    if (
        not isinstance(value, str)
        or not value
        or value in (".", "..")
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or any(ord(char) < 32 for char in value)
    ):
        raise UnsafePathError(f"Invalid file or folder name in {label}")
    return value


def checked_no_symlink(root: Path, relative: Path) -> Path:
    """Join `relative` under `root`, rejecting any symlink component along the way.

    Args:
        root: Vault root directory.
        relative: Already-validated relative path.

    Returns:
        The joined absolute path under `root`.

    Raises:
        UnsafePathError: If any component is a symlink.
    """
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise UnsafePathError(f"Refusing a path that traverses a symlink: {relative}")
    return current


def check_directory_no_symlink(root: Path, relative: Path) -> Path:
    """Verify every component of `relative` under `root` is an existing real directory.

    Args:
        root: Vault root directory.
        relative: Already-validated relative directory path.

    Returns:
        The verified absolute directory path.

    Raises:
        UnsafePathError: If any component is missing, unreadable, or not a real directory.
    """
    current = root
    for part in relative.parts:
        current = current / part
        try:
            mode = current.lstat().st_mode
        except OSError as exc:
            raise UnsafePathError(f"Cannot access vault directory {current}: {exc}") from exc
        if not stat.S_ISDIR(mode):
            raise UnsafePathError(f"Vault directory is not a real directory: {current}")
    return current


def resolve_regular_file_no_symlink(root: Path, relative: Path) -> Path:
    """Verify parent directories and target under `root` are real, non-symlink entries.

    Args:
        root: Vault root directory.
        relative: Already-validated relative file path.

    Returns:
        The verified absolute regular file path.

    Raises:
        UnsafePathError: If any parent is not a real directory or target is not a regular file.
    """
    parent = check_directory_no_symlink(root, relative.parent) if relative.parent != Path(".") else root
    target = parent / relative.name
    try:
        mode = target.lstat().st_mode
    except OSError as exc:
        raise UnsafePathError(f"Cannot access vault file {target}: {exc}") from exc
    if not stat.S_ISREG(mode):
        raise UnsafePathError(f"Target is not a regular file: {relative}")
    return target


def sync_directory(path: Path) -> None:
    """Flush directory entry updates to storage.

    Args:
        path: Directory whose entries changed.

    Raises:
        OSError: If opening or fsyncing the directory fails.
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _open_parent_directory(path: Path, *, create_parents: bool) -> int:
    """Open a destination's parent through directory descriptors, refusing symlinks."""
    if not hasattr(os, "O_NOFOLLOW") or not hasattr(os, "O_DIRECTORY"):
        raise OSError("Safe directory traversal is unsupported on this platform")

    if sys.platform == "darwin" and path.is_absolute():
        for alias, canonical in (("/tmp", "/private/tmp"), ("/var", "/private/var")):
            alias_path = Path(alias)
            if (path == alias_path or alias_path in path.parents) and os.path.realpath(alias) == canonical:
                path = Path(canonical, *path.relative_to(alias_path).parts)
                break

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    current_fd = os.open(path.anchor or ".", flags)
    parts = path.parent.parts[1:] if path.is_absolute() else path.parent.parts
    try:
        for part in parts:
            if part == ".":
                continue
            try:
                next_fd = os.open(part, flags, dir_fd=current_fd)
            except FileNotFoundError:
                if not create_parents:
                    raise
                with suppress(FileExistsError):
                    os.mkdir(part, dir_fd=current_fd)
                next_fd = os.open(part, flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = next_fd
        return current_fd
    except BaseException:
        os.close(current_fd)
        raise


def write_new_private_json(
    path: Path,
    payload: dict[str, Any] | list[Any],
    *,
    create_parents: bool = True,
    fsync: bool = False,
    indent: int = 2,
    trailing_newline: bool = True,
) -> None:
    """Atomically create a new `0600` JSON file without overwriting or following symlinks.

    Args:
        path: Destination file path, which must not already exist.
        payload: JSON-serializable object.
        create_parents: Create missing parent directories when True.
        fsync: When True, flush file contents and fsync the parent directory.
        indent: JSON indentation level.
        trailing_newline: Append a trailing newline when True.

    Raises:
        OSError: If creation, writing, or synchronization fails.
    """
    parent_fd = _open_parent_directory(path, create_parents=create_parents)
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(path.name, flags, 0o600, dir_fd=parent_fd)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=indent)
            if trailing_newline:
                handle.write("\n")
            if fsync:
                handle.flush()
                os.fsync(handle.fileno())
        if fsync:
            os.fsync(parent_fd)
    finally:
        os.close(parent_fd)


def write_private_json_atomic(path: Path, payload: dict[str, Any] | list[Any], *, indent: int = 2) -> None:
    """Atomically replace a JSON file with `0600` permissions without following symlinks.

    Args:
        path: Destination file path (must not be a symlink).
        payload: JSON-serializable object.
        indent: JSON indentation level.

    Raises:
        OSError: If the destination is a symlink or atomic replacement fails.
    """
    parent_fd = _open_parent_directory(path, create_parents=True)
    fd = -1
    tmp_name: str | None = None
    try:
        try:
            target_mode = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            target_mode = None
        if target_mode is not None and stat.S_ISLNK(target_mode):
            raise OSError(f"Refusing to overwrite symlink: {path}")

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        for _ in range(100):
            candidate = f".{path.name}.{secrets.token_hex(8)}.tmp"
            try:
                fd = os.open(candidate, flags, 0o600, dir_fd=parent_fd)
                tmp_name = candidate
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError("Could not allocate a private temporary file")

        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            json.dump(payload, handle, ensure_ascii=False, indent=indent)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        try:
            target_mode = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False).st_mode
        except FileNotFoundError:
            target_mode = None
        if target_mode is not None and stat.S_ISLNK(target_mode):
            raise OSError(f"Refusing to overwrite symlink: {path}")
        os.replace(tmp_name, path.name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        tmp_name = None
        os.fsync(parent_fd)
    finally:
        if fd != -1:
            os.close(fd)
        if tmp_name is not None:
            with suppress(FileNotFoundError):
                os.unlink(tmp_name, dir_fd=parent_fd)
        os.close(parent_fd)


def require_private_file(path: Path, *, label: str = "report") -> None:
    """Verify `path` is an existing regular non-symlink file with mode `0600`.

    Args:
        path: File path to inspect.
        label: Context label for error messages.

    Raises:
        UnsafePathError: If the path is a symlink, missing, or not mode `0600`.
    """
    if path.is_symlink() or not path.is_file():
        raise UnsafePathError(f"{label} must be an existing regular, non-symlink file")
    if path.stat().st_mode & 0o777 != 0o600:
        raise UnsafePathError(f"{label} must have private permissions (0600)")


def exclusive_move(source: Path, destination: Path) -> None:
    """Rename `source` to `destination` without overwriting an existing destination.

    Uses `renamex_np(RENAME_EXCL)` on macOS and `renameat2(RENAME_NOREPLACE)` on Linux.

    Args:
        source: Existing file or directory.
        destination: Destination path on the same filesystem.

    Raises:
        RuntimeError: If exclusive rename is unsupported on this platform.
        OSError: If the OS rename call fails.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        try:
            rename = libc.renamex_np
        except AttributeError as exc:
            raise RuntimeError("Exclusive rename is unavailable on this system") from exc
        rename.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
        result = rename(os.fsencode(source), os.fsencode(destination), 0x00000004)
    elif sys.platform.startswith("linux"):
        try:
            rename = libc.renameat2
        except AttributeError as exc:
            raise RuntimeError("Exclusive rename is unavailable on this system") from exc
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
        result = rename(-100, os.fsencode(source), -100, os.fsencode(destination), 1)
    else:
        raise RuntimeError("Exclusive rename is unsupported on this system")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(destination))
