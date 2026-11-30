"""Select backup source trees and enumerate their archive members."""

import stat
from collections.abc import Iterator
from pathlib import Path

from pylizlib.core.os.filesystem.tree import is_link_or_junction
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.domain import SnapDirAssociation
from pylizlib.core.os.snap.operations.archives import SnapshotIncompleteError
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.paths import assert_no_operational_storage
from pylizlib.core.os.snap.storage.tree import assert_no_symlinks, iter_tree_entries_strict


def select_existing_associations(associations: list[SnapDirAssociation]) -> list[SnapDirAssociation]:
    """Select the real local directories eligible for a partial pre-install backup.

    Args:
        associations (list[SnapDirAssociation]): Associations in snapshot order.

    Returns:
        list[SnapDirAssociation]: Present directories without linked path components, in the same order.
    """
    selected = []
    for association in associations:
        try:
            path = Path(association.original_path)
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if is_link_or_junction(path) or not stat.S_ISDIR(mode):
            continue
        assert_no_link_components(path)
        selected.append(association)
    return selected


def association_source(storage: SnapshotStorage, association: SnapDirAssociation, *, captured: bool) -> Path:
    """Resolve the tree selected for an associated-directory archive.

    Args:
        storage (SnapshotStorage): Snapshot storage for captured association trees.
        association (SnapDirAssociation): Association whose local or captured path is needed.
        captured (bool): Select the copy stored in the catalogue.

    Returns:
        Path: Root of the original or captured association tree.
    """
    return storage.child_path(association.directory_name) if captured else Path(association.original_path)


def validate_archive_destination(destination: Path, archived_roots: list[Path]) -> None:
    """Require the output ZIP to resolve outside every archived tree.

    Args:
        destination (Path): Initial archive destination before resolving name collisions.
        archived_roots (list[Path]): Trees the archive will enumerate.

    Returns:
        None: The destination resolves outside the sources.

    Raises:
        ValueError: A path cannot be resolved or the ZIP would be inside an archived tree.
    """
    try:
        resolved_destination = destination.resolve(strict=False)
        resolved_roots = [(root, root.resolve(strict=False)) for root in archived_roots]
    except Exception as error:
        raise ValueError(f"Cannot verify backup destination '{destination}': {error}") from error

    for source_root, resolved_root in resolved_roots:
        if resolved_destination.is_relative_to(resolved_root):
            raise ValueError(f"Backup destination '{destination}' is inside archived source '{source_root}'.")


def iter_associated_archive_members(storage: SnapshotStorage, associations: list[SnapDirAssociation], *, captured: bool) -> Iterator[tuple[Path, Path]]:
    """Enumerate every associated tree before yielding the first archive member.

    Args:
        storage (SnapshotStorage): Snapshot layout used for captured source paths.
        associations (list[SnapDirAssociation]): Exact roots selected for this archive.
        captured (bool): Read the captured copies from the catalogue.

    Yields:
        tuple[Path, Path]: Source entry and its relative archive name, including empty directories.

    Raises:
        SnapshotIncompleteError: A selected association is missing or ceases to be a directory.
    """
    sources = []
    missing_folders = []
    for association in associations:
        folder = association_source(storage, association, captured=captured)
        try:
            mode = folder.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            missing_folders.append(association.original_path)
            continue
        if not stat.S_ISDIR(mode):
            missing_folders.append(association.original_path)
            continue
        sources.append((association, folder))

    if missing_folders:
        raise SnapshotIncompleteError("Associated-directory backup", missing_folders)

    entries = []
    for association, folder in sources:
        entries.append((folder, Path(association.directory_name)))
        try:
            for tree_entry in iter_tree_entries_strict(folder):
                entries.append((tree_entry, Path(association.directory_name) / tree_entry.relative_to(folder)))
        except (FileNotFoundError, NotADirectoryError):
            missing_folders.append(association.original_path)

    if missing_folders:
        raise SnapshotIncompleteError("Associated-directory backup", missing_folders)

    yield from entries


def iter_snapshot_archive_members(storage: SnapshotStorage) -> Iterator[tuple[Path, Path]]:
    """Enumerate a stored snapshot tree after checking its layout and links.

    Args:
        storage (SnapshotStorage): Stored tree to include in the backup.

    Yields:
        tuple[Path, Path]: Source entry and archive name relative to the snapshot root.
    """
    snapshot_root = storage.root_path()
    assert_no_symlinks(snapshot_root)
    assert_no_operational_storage(snapshot_root)
    for tree_entry in iter_tree_entries_strict(snapshot_root):
        yield tree_entry, tree_entry.relative_to(storage.path_snapshot)
