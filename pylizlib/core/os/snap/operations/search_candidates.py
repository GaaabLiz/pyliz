"""Discover a bounded list of candidate files in snapshot association trees."""

import stat
from pathlib import Path

from pylizlib.core.os.filesystem.tree import iter_tree_entry_stats_strict
from pylizlib.core.os.snap.callbacks import SnapshotProgressCallback
from pylizlib.core.os.snap.domain import Snapshot


def _matches_extension(file_path: Path, extensions: list[str]) -> bool:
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


def collect_snapshot_files(
    snapshot: Snapshot,
    snapshot_path: Path,
    extensions: list[str],
    max_files: int,
    *,
    strict: bool = False,
    on_progress: SnapshotProgressCallback | None = None,
) -> tuple[list[Path], bool]:
    """Collect no more than the configured number of searchable file paths.

    Args:
        snapshot (Snapshot): Snapshot model used or mutated by this operation; association identities are retained
            where documented.
        snapshot_path (Path): Stored snapshot directory to validate or search.
        extensions (list[str]): Suffix filters, case-insensitive, with optional leading dots and compound
            suffixes; empty searches all files.
        max_files (int): Maximum candidate paths retained for one snapshot; later candidates are not visited after
            the limit.
        strict (bool): Propagate discovery errors and reject links in the stored tree.
        on_progress (SnapshotProgressCallback | None): Optional observer notified before each association and
            periodically during its traversal. Both counters are zero until the candidate total is known.

    Returns:
        tuple[list[Path], bool]: Paths in traversal order, capped at max_files, and whether discovery was
            cancelled.
    """
    files_to_search: list[Path] = []
    for dir_assoc in snapshot.directories:
        copied_dir_path = snapshot_path.joinpath(dir_assoc.directory_name)
        if on_progress and on_progress(copied_dir_path.name, 0, 0) is False:
            return files_to_search, True
        if strict:
            entries = ((path, stat.S_ISREG(info.st_mode)) for path, info in iter_tree_entry_stats_strict(copied_dir_path))
        else:
            if not copied_dir_path.is_dir():
                continue
            entries = ((path, path.is_file()) for path in copied_dir_path.rglob("*"))
        for index, (file_path, is_file) in enumerate(entries, 1):
            if on_progress and index % 128 == 0 and on_progress(file_path.name, 0, 0) is False:
                return files_to_search, True
            if is_file and _matches_extension(file_path, extensions):
                files_to_search.append(file_path)
                if len(files_to_search) >= max_files:
                    return files_to_search, False
    return files_to_search, False
