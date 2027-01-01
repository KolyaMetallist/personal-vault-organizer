"""Pure validation for relative paths and filename components."""

from __future__ import annotations

from pathlib import Path, PurePosixPath


class UnsafePathError(ValueError):
    """Raised when a relative path, name component, or vault target fails safety checks."""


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


def indexed_vault_path(folder: str, name: str) -> str:
    """Join an index `target_rel_path` and file name, treating `.` as the vault root.

    Args:
        folder: Indexed destination folder; `.` means the vault root.
        name: Indexed destination file or directory name.

    Returns:
        Normalized vault-relative POSIX path without a leading `./`.
    """
    return PurePosixPath(folder, name).as_posix()
