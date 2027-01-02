"""Shared safe filesystem, path-validation, Unicode, and private-JSON helpers."""

from __future__ import annotations

import csv
import ctypes
import json
import os
import secrets
import stat
import sys
import unicodedata
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Any, TextIO

from scripts.core.domain.path_rules import (
    UnsafePathError as UnsafePathError,
)
from scripts.core.domain.path_rules import (
    validate_name_component as validate_name_component,
)
from scripts.core.domain.path_rules import (
    validate_relative_path as validate_relative_path,
)


def nfc(value: str) -> str:
    """Normalize text to Unicode NFC so macOS NFD paths match NFC YAML/index keys.

    Args:
        value: Raw string path or file name.

    Returns:
        NFC-normalized string.
    """
    return unicodedata.normalize("NFC", value)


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


def _open_directory(path: Path, *, create: bool = False) -> int:
    """Open a directory through directory descriptors, refusing symlinks."""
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
    parts = path.parts[1:] if path.is_absolute() else path.parts
    try:
        for part in parts:
            if part == ".":
                continue
            try:
                next_fd = os.open(part, flags, dir_fd=current_fd)
            except FileNotFoundError:
                if not create:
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


def ensure_directory_no_symlink(path: Path) -> None:
    """Create missing directories without following existing symlink components.

    Args:
        path: Directory to open or create.

    Raises:
        OSError: If a component cannot be opened or created as a real directory.
    """
    os.close(_open_directory(path, create=True))


def stat_regular_file_no_symlink(path: Path) -> os.stat_result:
    """Inspect a regular file without following symlinks in its path.

    Args:
        path: File to inspect.

    Returns:
        File metadata.

    Raises:
        OSError: If the path is missing, unsafe, or not a regular file.
    """
    parent_fd = _open_directory(path.parent)
    try:
        result = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False)
        if not stat.S_ISREG(result.st_mode):
            raise OSError(f"Not a regular non-symlink file: {path}")
        return result
    finally:
        os.close(parent_fd)


def read_json_no_symlink(path: Path, *, private_label: str | None = None) -> Any:
    """Read JSON from a regular file without following symlinks in its path.

    Args:
        path: JSON file to read.
        private_label: Require mode `0600` when set; use this label in permission errors.

    Returns:
        The decoded JSON value.

    Raises:
        OSError: If the file is missing, unsafe, or unreadable.
        UnsafePathError: If private permissions are required but missing.
        JSONDecodeError: If the file does not contain valid JSON.
    """
    parent_fd = _open_directory(path.parent)
    try:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent_fd)
    finally:
        os.close(parent_fd)
    try:
        mode = os.fstat(fd).st_mode
        if not stat.S_ISREG(mode):
            raise OSError(f"Not a regular file: {path}")
        if private_label is not None:
            _require_private_mode(mode, private_label)
        with os.fdopen(fd, "r", encoding="utf-8") as handle:
            fd = -1
            return json.load(handle)
    finally:
        if fd != -1:
            os.close(fd)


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
    parent_fd = _open_directory(path.parent, create=create_parents)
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
    with _atomic_text_writer(path, private=True) as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=indent)
        handle.write("\n")


def write_text_atomic(path: Path, text: str) -> None:
    """Atomically write UTF-8 text without following symlinks in its path.

    Args:
        path: Destination file, which must not be a symlink.
        text: Content to write.

    Raises:
        OSError: If the destination is unsafe or atomic replacement fails.
    """
    with _atomic_text_writer(path, private=False) as handle:
        handle.write(text)


def write_csv_atomic(path: Path, rows: Iterable[Sequence[object]], *, private: bool = False) -> None:
    """Atomically write CSV rows without following symlinks in its path.

    Args:
        path: Destination file, which must not be a symlink.
        rows: Rows to write, header included.
        private: Create the file with `0600` permissions when True.

    Raises:
        OSError: If the destination is unsafe or atomic replacement fails.
    """
    with _atomic_text_writer(path, private=private) as handle:
        csv.writer(handle).writerows(rows)


def _existing_regular_mode(path: Path, parent_fd: int) -> int | None:
    """Return the existing file mode, or reject a non-regular destination."""
    try:
        mode = os.stat(path.name, dir_fd=parent_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(mode):
        raise OSError(f"Refusing to overwrite a non-regular file or symlink: {path}")
    return mode & 0o777


@contextmanager
def _atomic_text_writer(path: Path, *, private: bool) -> Iterator[TextIO]:
    """Yield a text stream for descriptor-relative, atomic file replacement."""
    parent_fd = _open_directory(path.parent, create=True)
    fd = -1
    tmp_name: str | None = None
    try:
        target_mode = _existing_regular_mode(path, parent_fd)

        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        for _ in range(100):
            candidate = f".{path.name}.{secrets.token_hex(8)}.tmp"
            try:
                fd = os.open(candidate, flags, 0o600 if private else 0o666, dir_fd=parent_fd)
                tmp_name = candidate
                break
            except FileExistsError:
                continue
        else:
            raise FileExistsError(f"Could not allocate a temporary file for {path}")

        mode = 0o600 if private else target_mode
        if mode is not None:
            os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            yield handle
            handle.flush()
            os.fsync(handle.fileno())
        _existing_regular_mode(path, parent_fd)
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
    """Verify a regular `0600` file without following symlinks in its path.

    Args:
        path: File path to inspect.
        label: Context label for error messages.

    Raises:
        UnsafePathError: If the path is unsafe, inaccessible, or not mode `0600`.
    """
    try:
        mode = stat_regular_file_no_symlink(path).st_mode
    except OSError as exc:
        raise UnsafePathError(f"{label} must be an existing regular file without symlinks in its path") from exc
    _require_private_mode(mode, label)


def _require_private_mode(mode: int, label: str) -> None:
    """Require exactly owner read/write permissions on an inspected file."""
    if stat.S_IMODE(mode) != 0o600:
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


class PendingDeletionError(OSError):
    """Files were hidden and the change committed, but their final unlink failed."""

    def __init__(self, leftovers: list[Path], errors: list[OSError]) -> None:
        self.leftovers = leftovers
        details = "; ".join(str(error) for error in errors)
        super().__init__(f"Could not delete hidden file(s) {', '.join(map(str, leftovers))}: {details}")


class DeferredRestoreError(OSError):
    """A block inside `deferred_unlink` failed and one or more hidden files could not be restored."""

    def __init__(self, original_error: BaseException, unrestored: list[tuple[Path, Path, BaseException]]) -> None:
        self.original_error = original_error
        self.unrestored = unrestored
        details = "; ".join(
            f"restore {original} from {hidden} failed ({restore_exc})"
            for original, hidden, restore_exc in unrestored
        )
        super().__init__(f"{original_error}; incomplete rollback: {details}")


@contextmanager
def deferred_unlink(paths: list[Path]) -> Iterator[None]:
    """Hide files during a block, delete them after success, and restore them on failure.

    Each file is exclusively renamed to a hidden sibling first, so a failure
    in the block (for example, a database commit) can put it back.

    Args:
        paths: Regular files to delete; each must be on the same filesystem as its directory.

    Yields:
        Nothing; run the commit step inside the block.

    Raises:
        DeferredRestoreError: If the block failed and one or more hidden files could not be restored.
        PendingDeletionError: If the block succeeded but a hidden file could not be unlinked.
    """
    staged: list[tuple[Path, Path]] = []
    try:
        for path in paths:
            hidden = path.with_name(f".{path.name}.pending-delete-{secrets.token_hex(8)}")
            exclusive_move(path, hidden)
            staged.append((path, hidden))
        yield
    except BaseException as exc:
        unrestored: list[tuple[Path, Path, BaseException]] = []
        for original, hidden in reversed(staged):
            try:
                exclusive_move(hidden, original)
            except (OSError, RuntimeError) as restore_exc:
                unrestored.append((original, hidden, restore_exc))
        if unrestored:
            raise DeferredRestoreError(exc, unrestored) from exc
        raise
    leftovers: list[Path] = []
    errors: list[OSError] = []
    for _, hidden in staged:
        try:
            hidden.unlink()
        except OSError as unlink_exc:
            leftovers.append(hidden)
            errors.append(unlink_exc)
    if leftovers:
        raise PendingDeletionError(leftovers, errors)
