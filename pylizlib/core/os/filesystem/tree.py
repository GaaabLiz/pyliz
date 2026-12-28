"""Strict filesystem tree traversal, rejecting symbolic links and junctions."""

import os
import stat
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from pylizlib.core.os.paths.containment import assert_destination_outside_source as assert_destination_outside_source

_excluded_sources: ContextVar[tuple[tuple[tuple[Path, ...], tuple[str, ...], tuple[Path, ...]], ...]] = ContextVar("excluded_source_directories", default=())


@contextmanager
def exclude_source_directories(roots: Iterable[Path], prefixes: tuple[str, ...], *, exact_paths: Iterable[Path] = ()) -> Iterator[None]:
    """Ignore matching real directories below the given source roots for the current operation.

    Args:
        roots (Iterable[Path]): Live source roots whose descendants may be omitted.
        prefixes (tuple[str, ...]): Directory name prefixes to omit below those roots.
        exact_paths (Iterable[Path]): Exact registered files or directories to omit below the roots. Directory
            descendants are omitted as part of the same entry; names are not interpreted as patterns.

    Yields:
        None: Run operations with the exclusions enabled in the current context.

    Raises:
        ValueError: A prefix is empty or contains a path separator.

    Notes:
        Nested scopes retain the exclusions established by their callers. Prefixes only match real
        directories below the roots.
    """
    if any(not prefix or "/" in prefix or "\\" in prefix for prefix in prefixes):
        raise ValueError("Directory exclusion prefixes must be nonempty basenames.")
    normalized_roots = tuple(Path(root).absolute() for root in roots)
    normalized_exact_paths = tuple(Path(path).absolute() for path in exact_paths)
    if any(not any(path.is_relative_to(root) for root in normalized_roots) for path in normalized_exact_paths):
        raise ValueError("Exact source exclusions must be descendants of an excluded source root.")
    scope = (normalized_roots, prefixes, normalized_exact_paths)
    token = _excluded_sources.set((*_excluded_sources.get(), scope))
    try:
        yield
    finally:
        _excluded_sources.reset(token)


def is_excluded_source_directory(path: Path) -> bool:
    """Check whether the active scope excludes a source directory.

    Args:
        path (Path): Candidate child of a live source root.

    Returns:
        bool: Whether the entry is a real directory covered by the current exclusion scope.
    """
    absolute = path.absolute()
    matches = any(
        prefixes and path.name.startswith(prefixes) and any(absolute != root and absolute.is_relative_to(root) for root in roots) for roots, prefixes, _exact_paths in _excluded_sources.get()
    )
    return matches and not is_link_or_junction(path) and path.is_dir()


def is_excluded_source_entry(path: Path) -> bool:
    """Check whether the active scope excludes this exact entry or a named directory.

    Args:
        path (Path): Candidate child of a live source root.

    Returns:
        bool: Whether an exact registered path or configured real directory is excluded.
    """
    absolute = Path(path).absolute()
    if any(absolute.is_relative_to(excluded) for _, _, exact_paths in _excluded_sources.get() for excluded in exact_paths):
        return True
    return is_excluded_source_directory(path)


def require_no_excluded_source_directories(root: Path, prefixes: tuple[str, ...], *, original_name: str | None = None) -> None:
    """Refuse to discard a tree that contains data omitted from ordinary captures.

    Args:
        root (Path): Live directory or displaced transaction tree to inspect.
        prefixes (tuple[str, ...]): Directory prefixes reserved for local recovery.
        original_name (str | None): The live basename when checking an entry moved for rollback.

    Returns:
        None: Once the tree has been checked.

    Raises:
        ValueError: A matching directory exists.
        OSError: The tree could not be inspected.
    """
    if not prefixes or not root.is_dir():
        return

    if (original_name or root.name).startswith(prefixes):
        raise ValueError(f"Cannot replace '{root}' without a safety backup: the recovery directory would be lost.")

    def fail(error: OSError) -> None:
        """Propagate walk errors instead of overlooking an unreadable directory.

        Args:
            error (OSError): Filesystem error detected by the walk.

        Returns:
            None: This callback always raises.
        """
        raise error

    for directory, children, _files in os.walk(root, onerror=fail):
        for name in children:
            if name.startswith(prefixes):
                raise ValueError(f"Cannot replace '{root}' without a safety backup: recovery directory '{Path(directory) / name}' would be lost.")


def is_link_or_junction(path: Path) -> bool:
    """Identify symbolic links and Windows junctions without traversing them.

    The optional junction API is looked up for compatibility with platforms
    that do not provide Path.is_junction.

    Args:
        path (Path): Entry to inspect, including a dangling symbolic link.

    Returns:
        bool: Whether the entry is a symbolic link or a Windows junction.

    Raises:
        OSError: If a platform entry check fails rather than reporting absence.
    """
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or (is_junction is not None and is_junction())


def iter_files_strict(root: Path) -> Iterator[Path]:
    """Enumerate regular files, rejecting links and propagating scan errors.

    Args:
        root (Path): Existing real directory to traverse with a depth-first stack.

    Yields:
        Path: Regular files in filesystem enumeration order; directories and special entries are omitted. No
            sorting or source mutation is performed.

    Raises:
        NotADirectoryError: If root is not a real directory.
        ValueError: If a link or junction is encountered.
        OSError: If stat or enumeration fails, including a missing root.
    """
    for path, _ in _iter_entries_strict(root, include_directories=False):
        yield path


def iter_tree_entries_strict(root: Path) -> Iterator[Path]:
    """Yield regular files and child directories, rejecting all links.

    The root itself is omitted. Directory entries are yielded before descent,
    preserving empty directories. Links are rejected instead of followed or
    silently skipped so archive and copy callers share one tree policy.
    Filesystem scan errors propagate to the caller.

    Args:
        root (Path): Existing real directory to traverse without following links.

    Yields:
        Path: Regular files and child directories in filesystem enumeration order. The root is excluded; empty
            child directories are retained.

    Raises:
        NotADirectoryError: If root is not a real directory.
        ValueError: If a link or junction is encountered.
        OSError: If stat or enumeration fails, including a missing root.
    """
    for path, _ in iter_tree_entry_stats_strict(root):
        yield path


def iter_tree_entry_stats_strict(
    root: Path,
    *,
    entry_filter: Callable[[Path, os.stat_result], bool] | None = None,
) -> Iterator[tuple[Path, os.stat_result]]:
    """Yield child entries with the metadata already collected by the strict scan.

    Args:
        root (Path): Existing real directory to traverse without following links.
        entry_filter (Callable | None): Optional predicate applied to the validated root and before a child entry is
            yielded or a directory is traversed. Returning False prunes that path and its descendants.

    Yields:
        tuple[Path, os.stat_result]: Regular files and child directories with their non-following stat data. The
            root is excluded and the traversal order matches iter_tree_entries_strict().

    Raises:
        NotADirectoryError: If root is not a real directory.
        ValueError: If a link or junction is encountered.
        OSError: If stat or enumeration fails, including a missing root.
    """
    yield from _iter_entries_strict(root, include_directories=True, entry_filter=entry_filter)


def assert_no_symlinks(root: Path) -> None:
    """Reject symlinks and junctions anywhere in a tree before copying it.

    Args:
        root (Path): Real directory whose descendants are inspected without following links. Other special entries
            are not rejected here.

    Returns:
        None: If no symbolic link or junction was observed.

    Raises:
        NotADirectoryError: If root is not a real directory.
        ValueError: If a descendant is a link or a directory becomes a link.
        OSError: If stat or enumeration fails.

    Notes:
        Callers still need post-copy checks for changes concurrent with traversal.
    """
    try:
        root_mode = root.lstat().st_mode
    except FileNotFoundError:
        raise
    if not stat.S_ISDIR(root_mode) or is_link_or_junction(root):
        raise NotADirectoryError(f"Directory tree '{root}' is not a real directory.")

    pending = [root]
    while pending:
        current = pending.pop()
        if is_link_or_junction(current):
            raise ValueError(f"Directory tree contains symbolic link '{current}'.")
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                if is_excluded_source_entry(entry_path):
                    continue
                mode = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISLNK(mode) or is_link_or_junction(entry_path):
                    raise ValueError(f"Directory tree contains symbolic link '{entry.path}'.")
                if stat.S_ISDIR(mode):
                    pending.append(Path(entry.path))


def _iter_entries_strict(
    root: Path,
    *,
    include_directories: bool,
    entry_filter: Callable[[Path, os.stat_result], bool] | None = None,
) -> Iterator[tuple[Path, os.stat_result]]:
    """Apply one traversal/link policy for both public entry enumerators.

    Args:
        root (Path): Existing real directory checked lazily on first iteration.
        include_directories (bool): Yield child directories before descent when True; otherwise retain only
            regular files. Special entries remain omitted.
        entry_filter (Callable | None): Optional predicate applied to the validated root and before a child entry is
            yielded or a directory is traversed. Returning False prunes that path and its descendants.

    Yields:
        tuple[Path, os.stat_result]: Accepted entries and their stat data in filesystem/stack traversal order.

    Raises:
        NotADirectoryError: If root is not a real directory.
        ValueError: If a link or junction is encountered.
        OSError: If stat or enumeration fails.
    """
    root = Path(root)
    root_info = root.lstat()
    root_mode = root_info.st_mode
    if is_link_or_junction(root) or not stat.S_ISDIR(root_mode):
        raise NotADirectoryError(f"Archive source '{root}' is not a directory.")
    if entry_filter is not None and not entry_filter(root, root_info):
        return
    pending = [root]
    while pending:
        with os.scandir(pending.pop()) as entries:
            for entry in entries:
                path = Path(entry.path)
                if is_excluded_source_entry(path):
                    continue
                entry_stat = path.lstat() if os.name == "nt" else entry.stat(follow_symlinks=False)
                mode = entry_stat.st_mode
                if stat.S_ISLNK(mode) or is_link_or_junction(path):
                    raise ValueError(f"Directory tree contains symbolic link '{path}'.")
                if entry_filter is not None and not entry_filter(path, entry_stat):
                    continue
                if stat.S_ISDIR(mode):
                    if include_directories:
                        yield path, entry_stat
                    pending.append(path)
                elif stat.S_ISREG(mode):
                    yield path, entry_stat


def tree_size_bytes(source: Path) -> int:
    """Count source file bytes for progress, propagating walk and stat failures.

    Args:
        source (Path): Source file or directory whose contents or metadata are read.

    Returns:
        int: Sum of file byte sizes used as a progress estimate; scanning errors are not ignored.
    """

    def raise_walk_error(error: OSError) -> None:
        """Propagate a walk failure instead of treating an incomplete scan as success.

        Args:
            error (OSError): Original failure to propagate or preserve as the cause of a rollback failure.

        Returns:
            None: No return value.
        """
        raise error

    total = 0

    # os.walk does not descend into symlink directories unless asked.
    for current, directories, files in os.walk(source, onerror=raise_walk_error):
        directories[:] = [name for name in directories if not (Path(current) / name).is_symlink() and not is_excluded_source_entry(Path(current) / name)]
        for name in files:
            path = Path(current) / name
            if not is_excluded_source_entry(path):
                total += path.stat().st_size
    return total
