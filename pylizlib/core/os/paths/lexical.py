"""Cross-platform lexical paths without resolving filesystem links."""

import os
from collections.abc import Callable
from pathlib import Path, PurePosixPath, PureWindowsPath

from pylizlib.core.os.windows.drives import get_drive_type, get_mapped_drive_unc_root, is_unc_path


def is_absolute_path(value: str) -> bool:
    """Recognize an explicit POSIX or Windows root on any host.

    Args:
        value (str): Path spelling; invalid non-string values are tolerated.

    Returns:
        bool: False for empty, NUL-containing or drive-relative paths, otherwise whether either supported flavour
            considers the path absolute.
    """
    if not isinstance(value, str) or not value or "\x00" in value:
        return False
    windows_path = PureWindowsPath(value)
    if windows_path.drive and not windows_path.root:
        return False
    return PurePosixPath(value).is_absolute() or windows_path.is_absolute()


def normalize_mapped_drive(path: PureWindowsPath, *, unc_root: Callable[[str], str] | None = None) -> str:
    """Replace a mapped drive prefix while preserving its lexical suffix.

    Args:
        path (PureWindowsPath): Absolute drive-letter path to normalize.
        unc_root (Callable[[str], str] | None): Drive-letter lookup, or the native Windows adapter when omitted.

    Returns:
        str: UNC path with forward slashes and unresolved parent/link components.

    Raises:
        ValueError: If the mapping cannot be resolved; native errors are chained.
    """
    try:
        mapped_root = PureWindowsPath((unc_root or get_mapped_drive_unc_root)(path.drive[0]))
    except (AttributeError, OSError) as error:
        raise ValueError(f"Cannot resolve mapped network drive '{path.drive}' to a UNC path. Use the UNC path directly.") from error
    drive_root = PureWindowsPath(f"{path.drive}\\")
    suffix = path.relative_to(drive_root)
    return mapped_root.joinpath(*suffix.parts).as_posix()


def normalize_rooted_path(value: str, *, allow_relative: bool = True, path_label: str = "Path", drive_type: Callable[[str], int] | None = None, unc_root: Callable[[str], str] | None = None) -> str:
    """Return an absolute, lexically normalized path without following symlinks.

    Args:
        value (str): Non-empty POSIX or Windows path without NUL characters.
        allow_relative (bool): Whether to anchor a relative path to CWD.
        path_label (str): Subject used in validation messages; defaults to Path.
        drive_type (Callable[[str], int] | None): Optional drive-letter type lookup. Omitted uses the native
            Windows adapter, called only on Windows.
        unc_root (Callable[[str], str] | None): Optional mapped-drive UNC lookup.

    Returns:
        str: Rooted spelling with forward slashes; links and parent components remain unresolved. Windows remote
            drives are converted to UNC.

    Raises:
        TypeError: If value is not a string.
        ValueError: If the input is invalid or a required UNC lookup fails.
        OSError: If CWD or a native drive operation cannot be read.

    Notes:
        The path need not exist. This operation does not establish containment.
    """
    if not isinstance(value, str):
        raise TypeError(f"{path_label} must be a string.")
    if not value or "\x00" in value:
        raise ValueError(f"{path_label} must be a non-empty path without NUL characters.")

    # Recognize foreign Windows syntax without interpreting it as a local relative path.
    windows_path = PureWindowsPath(value)
    if windows_path.drive and not windows_path.root:
        raise ValueError(f"Drive-relative paths are not supported: {value!r}.")

    if windows_path.is_absolute():
        if os.name == "nt" and not is_unc_path(windows_path) and (drive_type or get_drive_type)(windows_path.drive[0]) == 4:
            return normalize_mapped_drive(windows_path, unc_root=unc_root)
        return windows_path.as_posix()

    # POSIX roots remain lexical and do not cause filesystem link resolution.
    posix_path = PurePosixPath(value)
    if posix_path.is_absolute():
        return posix_path.as_posix()

    if not allow_relative:
        raise ValueError(f"{path_label} must be absolute; relative path {value!r} cannot be resolved safely.")

    # Anchor without resolving links or collapsing ``..`` across a symlink.
    return (Path.cwd() / Path(value)).as_posix()


def get_second_to_last_directory(path):
    """
    Get the second to last directory in a path as a string
    :param path: path string to get the second to last directory from
    :return: the second to last directory in the path as a string (only name not path).

    Args:
        path (str | Path): Path spelling to inspect.

    Returns:
        str | None: The second-to-last normalized component, or None if fewer than two components exist.
    """

    # Divide il percorso in una lista di componenti
    path_components = os.path.normpath(path).split(os.sep)

    # Controlla che il percorso abbia almeno due componenti
    if len(path_components) < 2:
        return None

    # Restituisce il secondo componente dal fondo della lista
    return path_components[-2]


def get_filename(path):
    """
    Get the filename from a path
    :param path: path to get the filename from
    :return: the filename from the path

    Args:
        path (str | Path): Path spelling whose final component is requested.

    Returns:
        str: Final path component, or an empty string for a trailing separator.
    """
    return os.path.basename(path)


def get_filename_no_ext(path):
    """
    Get the filename without the extension from a path
    :param path: path to get the filename without the extension from
    :return: the filename without the extension from the path

    Args:
        path (str | Path): Path spelling whose final component is requested.

    Returns:
        str: Final component without its final extension.
    """
    return os.path.splitext(os.path.basename(path))[0]


def validate_directory_component(value: str, field_name: str = "directory name", allow_empty: bool = False) -> str:
    """Validate one relative component without rewriting the input.

    Args:
        value (str): Component to retain unchanged; separators, colon, NUL, dot/parent,
            absolute paths and an empty value are rejected unless allow_empty permits it.
        field_name (str): Human-readable field label included in validation errors.
        allow_empty (bool): Permit exactly the empty string when True, default False.

    Returns:
        str: The original accepted component, without normalization or sanitization.

    Raises:
        TypeError: If value is not a string.
        ValueError: If the component violates the rules above.

    Notes:
        This is not a complete Windows reserved-name or cross-filesystem filename validator. Whitespace is not
        stripped and names are never silently rewritten.
    """
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string.")
    if allow_empty and value == "":
        return value
    if not value or value in {".", ".."} or "/" in value or "\\" in value or ":" in value or "\x00" in value or Path(value).is_absolute() or Path(value).name != value:
        raise ValueError(f"{field_name} must be a single relative path component: {value!r}.")
    return value


def matches_extension(file_path: Path, extensions: list[str]) -> bool:
    """Apply a case-insensitive suffix filter, including compound suffixes.

    Args:
        file_path (Path): Native candidate file path to filter, inspect or search.
        extensions (list[str]): Suffix filters, case-insensitive, with optional leading dots and compound
            suffixes; empty searches all files.

    Returns:
        bool: Whether the path matches the enabled suffix filters.
    """
    if not extensions:
        return True
    normalized = [extension.casefold() if extension.startswith(".") else f".{extension.casefold()}" for extension in extensions]
    name = file_path.name.casefold()
    return any(name.endswith(extension) for extension in normalized if extension != ".")
