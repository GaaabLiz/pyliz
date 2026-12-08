"""Read, summarize and assemble consistent views of a catalogue."""

import stat
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import cast

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.tree import iter_tree_entry_stats_strict
from pylizlib.core.os.snap.domain import SnapDirAssociation, Snapshot, SnapshotBackupInfo, SnapshotCatalogueStatistics, SnapshotCatalogueView, SnapshotFileInfo, SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.catalogue.sorting import chronological_key
from pylizlib.core.os.snap.storage.catalogue import read_catalogue, read_snapshot_by_id
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.journal.recovery import ForeignLocalTransactionError, SnapshotRecoveryService
from pylizlib.core.os.snap.storage.paths import get_snapshot_child_path


class CatalogueReadService:
    """Read snapshots and produce a consistent view under the catalogue gate.

    Attributes:
        path_catalogue (Path): Catalogue root held by the caller.
        settings (SnapshotSettings): Live settings controlling metadata and backup reads.
    """

    def __init__(self, path_catalogue: Path, settings: SnapshotSettings):
        """Bind the selected catalogue for this read.

        Args:
            path_catalogue (Path): Catalogue root held by the caller.
            settings (SnapshotSettings): Live catalogue settings.

        Returns:
            None: The service retains its dependencies by reference.
        """
        self.path_catalogue = path_catalogue
        self.settings = settings

    def load_catalogue_snapshots(self, *, strict: bool = False, require_complete: bool = False, unreadable_snapshots: list[tuple[Path, str]] | None = None) -> list[Snapshot]:
        """Load snapshot metadata and recover its pending changes under the caller's catalogue gate.

        Args:
            strict (bool): Propagate filesystem errors while scanning entries.
            require_complete (bool): Require valid metadata for every candidate directory.
            unreadable_snapshots (list[tuple[Path, str]] | None): Optional collector for skipped paths and reasons.

        Returns:
            list[Snapshot]: Loaded snapshots refreshed by recovery where needed.
        """
        logger.debug("Loading snapshot catalogue path=%s strict=%s require_complete=%s", self.path_catalogue, strict, require_complete)
        SnapshotRecoveryService.recover_pending_transactions(self.path_catalogue)
        report_phase(SnapshotOperationPhase.READING)
        snapshots = read_catalogue(self.path_catalogue, self.settings, strict=strict, require_complete=require_complete, unreadable_snapshots=unreadable_snapshots)
        readable = []
        for snapshot in snapshots:
            storage = SnapshotStorage.for_snapshot(snapshot, self.path_catalogue, self.settings)
            try:
                SnapshotRecoveryService.recover_snapshot_transactions(storage)
            except ForeignLocalTransactionError as error:
                if require_complete or self.settings.client_state_directory is None:
                    raise
                if unreadable_snapshots is not None:
                    unreadable_snapshots.append((storage.path_snapshot, str(error)))
                logger.warning("Snapshot %s requires recovery by its original client.", snapshot.id)
            else:
                readable.append(snapshot)
        logger.debug("Loaded snapshot catalogue path=%s snapshots=%s", self.path_catalogue, len(readable))
        return readable

    def load_snapshot_by_id(self, snap_id: str) -> Snapshot | None:
        """Load and recover one published snapshot under the caller's catalogue gate.

        Args:
            snap_id (str): ID of the requested snapshot.

        Returns:
            Snapshot | None: Matching snapshot refreshed by recovery, or None if its metadata could not be loaded.
        """
        logger.debug("Loading snapshot metadata path=%s snapshot=%s", self.path_catalogue, snap_id)
        SnapshotRecoveryService.recover_pending_transactions(self.path_catalogue)
        report_phase(SnapshotOperationPhase.READING)
        snapshot = read_snapshot_by_id(self.path_catalogue, snap_id, self.settings)
        if snapshot is not None:
            SnapshotRecoveryService.recover_snapshot_transactions(SnapshotStorage.for_snapshot(snapshot, self.path_catalogue, self.settings))
            logger.debug("Loaded snapshot metadata snapshot=%s", snap_id)
        else:
            logger.debug("Snapshot metadata not found or unreadable snapshot=%s catalogue=%s", snap_id, self.path_catalogue)
        return snapshot

    def collect_catalogue_overview(
        self,
        snapshots: list[Snapshot],
        *,
        unreadable_snapshots: tuple[tuple[Path, str], ...],
        get_statistics: Callable[[], SnapshotCatalogueStatistics],
        list_backups: Callable[[Path], list[SnapshotBackupInfo]],
    ) -> SnapshotCatalogueView:
        """Assemble dashboard data for snapshots already loaded under the catalogue gate.

        Args:
            snapshots (list[Snapshot]): Published snapshots from the current read.
            unreadable_snapshots (tuple[tuple[Path, str], ...]): Skipped snapshot paths and their read errors.
            get_statistics (Callable[[], SnapshotCatalogueStatistics]): Measure the loaded snapshots.
            list_backups (Callable[[Path], list[SnapshotBackupInfo]]): Read the backup listing for a directory.

        Returns:
            SnapshotCatalogueView: Snapshots, optional statistics and the backup listing. A missing backup directory
                gives an empty list. Failed statistics or backup reads give None for the affected field.
        """
        report_phase(SnapshotOperationPhase.READING)
        statistics = None
        try:
            statistics = get_statistics()
        except (OSError, ValueError) as error:
            logger.warning(f"Cannot calculate catalogue statistics: {error}")

        backups = []
        backup_path = self.settings.backup_path
        if backup_path is not None:
            try:
                backup_path.stat()
                backups = list_backups(backup_path)
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as error:
                logger.warning(f"Cannot list backups in '{backup_path}': {error}")
                backups = None
        return SnapshotCatalogueView(snapshots, statistics, backups, unreadable_snapshots)


def collect_catalogue_statistics(path_catalogue: Path, snapshots: list[Snapshot], backup_count: int | None) -> SnapshotCatalogueStatistics:
    """Collect all content metrics in one pass over the loaded snapshots.

    Args:
        path_catalogue (Path): Catalogue containing the stored association copies.
        snapshots (list[Snapshot]): Validated published snapshots read under the catalogue lock.
        backup_count (int | None): Recognized archive count, or None if skipped.

    Returns:
        SnapshotCatalogueStatistics: Immutable summary of the supplied snapshots and archive count.
    """
    total_size_bytes = file_count = directory_count = 0
    largest_file_key = oldest = newest = None

    for snapshot in snapshots:
        created = snapshot.date_created
        date_key = (chronological_key(created), snapshot.id)
        if oldest is None or date_key < oldest[0]:
            oldest = (date_key, created)
        if newest is None or date_key > newest[0]:
            newest = (date_key, created)

        for association in snapshot.directories:
            for relative_path, size_bytes in _iter_association_entries(path_catalogue, snapshot.id, association):
                if size_bytes is None:
                    directory_count += 1
                    continue
                total_size_bytes += size_bytes
                file_count += 1
                candidate = (size_bytes, snapshot.id, association.folder_id, relative_path)
                if largest_file_key is None or candidate > largest_file_key:
                    largest_file_key = candidate

    largest_file = None
    if largest_file_key is not None:
        size_bytes, snapshot_id, folder_id, relative_path = largest_file_key
        largest_file = SnapshotFileInfo(snapshot_id, folder_id, relative_path, size_bytes)

    return SnapshotCatalogueStatistics(
        catalogue_path=path_catalogue,
        snapshot_count=len(snapshots),
        total_size_bytes=total_size_bytes,
        file_count=file_count,
        directory_count=directory_count,
        largest_file=largest_file,
        oldest_snapshot_date=oldest[1] if oldest is not None else None,
        newest_snapshot_date=newest[1] if newest is not None else None,
        backup_count=backup_count,
    )


def _iter_association_entries(path_catalogue: Path, snapshot_id: str, association: SnapDirAssociation) -> Iterator[tuple[str, int | None]]:
    """Enumerate captured sizes, falling back to a metadata-only scan for legacy copies.

    Args:
        path_catalogue (Path): Catalogue containing the published snapshot.
        snapshot_id (str): ID of the published snapshot.
        association (SnapDirAssociation): Validated association with its persisted storage name.

    Yields:
        tuple[str, int | None]: Association-relative POSIX path and file size in bytes. Directory sizes are None
            and the association root is included as a directory.
    """
    manifest = association.integrity_manifest
    if manifest is not None:
        for relative_path, entry in manifest.items():
            yield relative_path, cast(int, entry["size"]) if entry["type"] == "file" else None
        return

    root = get_snapshot_child_path(snapshot_id, path_catalogue, association.directory_name)
    yield ".", None
    for path, entry_stat in iter_tree_entry_stats_strict(root):
        yield path.relative_to(root).as_posix(), entry_stat.st_size if stat.S_ISREG(entry_stat.st_mode) else None
