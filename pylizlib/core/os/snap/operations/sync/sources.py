"""Inspect sync source identities and the impact on stored associations."""

import stat
from collections.abc import Iterable
from pathlib import Path

from pylizlib.core.os.filesystem.tree import exclude_source_directories, is_excluded_source_entry, iter_files_strict
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.storage.client_paths import mapped_paths_for
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.destinations import validate_associations_outside_backups
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry

SyncSourceIdentity = tuple[str, Path, int, int]


def _matches_external_exclusion(path: Path, device: int, inode: int) -> bool:
    """Verify a caller-owned exclusion still identifies the same regular tree entry.

    Args:
        path (Path): Exact source entry to verify.
        device (int): Expected filesystem device identifier.
        inode (int): Expected filesystem inode identifier.

    Returns:
        bool: Whether the path still identifies the expected directory or regular file.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
        return False
    assert_no_link_components(path)
    return info.st_dev == device and info.st_ino == inode


def inspect_sync_sources(
    storage: SnapshotStorage,
    additional_excluded_source_entries: Iterable[tuple[Path, int, int]] = (),
) -> tuple[tuple[SyncSourceIdentity, ...], tuple[Path, ...]]:
    """Inspect the live roots and their effect on the stored copies.

    Args:
        storage (SnapshotStorage): Model and paths for the snapshot whose sources are being checked.
        additional_excluded_source_entries (Iterable[tuple[Path, int, int]]): Exact retained paths with expected
            device and inode identities to omit from the live sources.

    Returns:
        tuple[tuple[SyncSourceIdentity, ...], tuple[Path, ...]]: Source IDs, paths, devices and inodes, followed by
            the paths that would empty a stored copy. Both tuples follow association order.

    Raises:
        FileNotFoundError: A source is missing or is not a directory.
    """
    additional_exclusions = tuple((Path(path).absolute(), device, inode) for path, device, inode in additional_excluded_source_entries)
    paths = mapped_paths_for(storage)
    if paths is None:
        validate_associations_outside_backups(storage.snapshot, storage.settings.backup_path)
    sources: list[SyncSourceIdentity] = []
    emptying_paths: list[Path] = []
    retained = RetainedOriginalRegistry.for_catalogue(storage.path_catalogue, storage.settings)
    for association in storage.snapshot.directories:
        path = Path(association.original_path) if paths is None else paths[association.folder_id]
        assert_no_link_components(path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            info = None
        if info is None or not stat.S_ISDIR(info.st_mode):
            raise FileNotFoundError(f"Original path '{path}' does not exist or is not a directory. Update aborted.")
        sources.append((association.folder_id, path, info.st_dev, info.st_ino))
        stored = storage.child_path(association.directory_name)
        external_exclusions = tuple(
            excluded for excluded, device, inode in additional_exclusions if excluded != path and excluded.is_relative_to(path) and _matches_external_exclusion(excluded, device, inode)
        )
        with exclude_source_directories(
            (path,),
            storage.settings.local_source_excluded_directory_prefixes,
            exact_paths=tuple(dict.fromkeys((*retained.paths_below((path,)), *external_exclusions))),
        ):
            if would_empty_copy(path, stored):
                emptying_paths.append(path)
    return tuple(sources), tuple(emptying_paths)


def would_empty_copy(source: Path, stored: Path) -> bool:
    """Check whether a replacement clears the stored tree or removes all its files.

    Args:
        source (Path): Live source or staged replacement.
        stored (Path): Currently stored association directory.

    Returns:
        bool: True if the replacement would clear the tree or leave it without any of its files.
    """
    if next((entry for entry in source.iterdir() if not is_excluded_source_entry(entry)), None) is None:
        return next(stored.iterdir(), None) is not None
    return next(iter_files_strict(source), None) is None and next(iter_files_strict(stored), None) is not None
