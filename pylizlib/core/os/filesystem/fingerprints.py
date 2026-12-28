"""SHA-256 tree fingerprints for detecting observable source changes."""

import hashlib
import os
import stat
from collections.abc import Callable
from pathlib import Path

from pylizlib.core.os.filesystem.atomic import AtomicFile
from pylizlib.core.os.filesystem.tree import assert_no_symlinks, is_excluded_source_entry
from pylizlib.core.os.filesystem.tree import is_link_or_junction as _is_link_or_junction


def fingerprint_tree(
    root: Path,
    *,
    progress_callback: Callable[[int], None] | None = None,
) -> dict[str, tuple[str, int | str]]:
    """Fingerprint source files and directories, rejecting links and special files.

    This scan representation is distinct from the persisted integrity manifest.

    Args:
        root (Path): Root directory for the tree operation; link and existence policy is described above.
        progress_callback (Callable[[int], None] | None): Optional observer receiving cumulative file bytes hashed
            during this scan. It receives zero once before hashing and the final total after the scan, including for
            empty trees. Observer exceptions propagate.

    Returns:
        dict[str, tuple[str, int | str]]: Relative path fingerprint preserving empty directories, file SHA-256
            digests and byte sizes.

    Raises:
        NotADirectoryError: A required real directory is missing, is a link, or has another entry type.
        ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
    """
    assert_no_symlinks(root)
    root_info = root.lstat()
    if _is_link_or_junction(root) or not stat.S_ISDIR(root_info.st_mode):
        raise NotADirectoryError(f"Copy source '{root}' is not a real directory.")

    manifest: dict[str, tuple[str, int | str]] = {".": ("directory", 0)}
    observed: dict[str, tuple[Path, os.stat_result]] = {".": (root, root_info)}
    bytes_hashed = 0
    if progress_callback is not None:
        progress_callback(bytes_hashed)
    pending = [root]
    while pending:
        current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                entry_path = Path(entry.path)
                if is_excluded_source_entry(entry_path):
                    continue
                relative = entry_path.relative_to(root).as_posix()
                entry_info = entry_path.lstat() if os.name == "nt" else entry.stat(follow_symlinks=False)
                mode = entry_info.st_mode
                if stat.S_ISLNK(mode) or _is_link_or_junction(entry_path):
                    raise ValueError(f"Verified copy does not accept symbolic links: '{entry.path}'.")
                observed[relative] = (entry_path, entry_info)
                if stat.S_ISDIR(mode):
                    manifest[relative] = ("directory", 0)
                    pending.append(Path(entry.path))
                elif stat.S_ISREG(mode):
                    digest = hashlib.sha256()
                    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
                    flags |= getattr(os, "O_NOFOLLOW", 0)
                    descriptor = os.open(entry.path, flags)
                    with os.fdopen(descriptor, "rb") as file:
                        opened = os.fstat(file.fileno())
                        if not _same_fingerprint_metadata(observed[relative][1], opened):
                            raise OSError(f"Source file '{entry.path}' changed while fingerprinting it.")
                        for chunk in iter(lambda: file.read(1024 * 1024), b""):
                            digest.update(chunk)
                            bytes_hashed += len(chunk)
                            if progress_callback is not None:
                                progress_callback(bytes_hashed)
                        finished = os.fstat(file.fileno())
                    initial = observed[relative][1]
                    if not _same_fingerprint_metadata(initial, finished):
                        raise OSError(f"Source file '{entry.path}' changed while fingerprinting it.")
                    manifest[relative] = (digest.hexdigest(), finished.st_size)
                else:
                    raise ValueError(f"Verified copy does not accept special file '{entry.path}'.")

    for relative, (path, initial) in observed.items():
        try:
            current_info = path.lstat()
        except OSError as error:
            raise OSError(f"Source entry '{path}' changed while fingerprinting it.") from error
        if not _same_fingerprint_metadata(initial, current_info):
            raise OSError(f"Source entry '{path}' changed while fingerprinting it.")

    if progress_callback is not None:
        progress_callback(bytes_hashed)
    return manifest


def _same_fingerprint_metadata(before: os.stat_result, after: os.stat_result) -> bool:
    """Check whether an entry kept the metadata that bounds one fingerprint scan.

    Args:
        before (os.stat_result): Metadata captured before an entry was traversed or read.
        after (os.stat_result): Metadata captured after that work.

    Returns:
        bool: Whether identity, type, size and observable modification times still match.
    """
    if not os.path.samestat(before, after) or stat.S_IFMT(before.st_mode) != stat.S_IFMT(after.st_mode):
        return False
    if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
        return False
    return os.name == "nt" or before.st_ctime_ns == after.st_ctime_ns


def fingerprint_file(path: Path, *, expected: os.stat_result | None = None, label: str = "File") -> str:
    """Hash a regular file while checking identity and observed metadata changes.

    Args:
        path (Path): File to open without following a leaf link.
        expected (os.stat_result | None): Optional previous non-following stat.
        label (str): Subject used in diagnostics.

    Returns:
        str: Hexadecimal SHA-256 digest.

    Raises:
        ValueError: If the entry is not regular.
        OSError: If reading fails or a change is detected.
    """
    before = path.lstat() if expected is None else expected
    if not stat.S_ISREG(before.st_mode):
        raise ValueError(f"{label} '{path}' is not a regular file.")
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    digest = hashlib.sha256()
    with os.fdopen(AtomicFile.open_file(path, flags), "rb") as source:
        opened = os.fstat(source.fileno())
        if not os.path.samestat(before, opened):
            raise OSError(f"{label} '{path}' changed while opening it.")
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
        after = os.fstat(source.fileno())
    changed = (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
    if os.name != "nt":
        changed = changed or before.st_ctime_ns != after.st_ctime_ns
    if changed:
        raise OSError(f"{label} '{path}' changed while fingerprinting it.")
    return digest.hexdigest()
