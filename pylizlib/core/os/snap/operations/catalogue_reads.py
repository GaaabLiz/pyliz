"""Coordinate catalogue lookups and assemble the dashboard overview."""

from collections.abc import Callable
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import Snapshot, SnapshotBackupInfo, SnapshotCatalogueStatistics, SnapshotCatalogueView, SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.storage.catalogue import read_catalogue, read_snapshot_by_id
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.journal.recovery import SnapshotRecoveryService


def load_catalogue_snapshots(path_catalogue: Path, settings: SnapshotSettings, *, strict: bool = False, require_complete: bool = False) -> list[Snapshot]:
    """Load snapshot metadata and recover its pending changes under the caller's catalogue gate.

    Args:
        path_catalogue (Path): Catalogue root held by the caller.
        settings (SnapshotSettings): Settings that select the metadata filename.
        strict (bool): Propagate filesystem errors while scanning entries.
        require_complete (bool): Require valid metadata for every candidate directory.

    Returns:
        list[Snapshot]: Loaded snapshots refreshed by recovery where needed.
    """
    SnapshotRecoveryService.recover_pending_transactions(path_catalogue)
    report_phase(SnapshotOperationPhase.READING)
    snapshots = read_catalogue(path_catalogue, settings, strict=strict, require_complete=require_complete)
    for snapshot in snapshots:
        SnapshotRecoveryService.recover_snapshot_transactions(SnapshotStorage.for_snapshot(snapshot, path_catalogue, settings))
    return snapshots


def load_snapshot_by_id(path_catalogue: Path, snap_id: str, settings: SnapshotSettings) -> Snapshot | None:
    """Load and recover one published snapshot under the caller's catalogue gate.

    Args:
        path_catalogue (Path): Catalogue root held by the caller.
        snap_id (str): ID of the requested snapshot.
        settings (SnapshotSettings): Settings that select the metadata filename.

    Returns:
        Snapshot | None: Matching snapshot refreshed by recovery, or None if its metadata could not be loaded.
    """
    SnapshotRecoveryService.recover_pending_transactions(path_catalogue)
    report_phase(SnapshotOperationPhase.READING)
    snapshot = read_snapshot_by_id(path_catalogue, snap_id, settings)
    if snapshot is not None:
        SnapshotRecoveryService.recover_snapshot_transactions(SnapshotStorage.for_snapshot(snapshot, path_catalogue, settings))
    return snapshot


def collect_catalogue_overview(
    snapshots: list[Snapshot],
    settings: SnapshotSettings,
    *,
    get_statistics: Callable[[], SnapshotCatalogueStatistics],
    list_backups: Callable[[Path], list[SnapshotBackupInfo]],
) -> SnapshotCatalogueView:
    """Assemble dashboard data for snapshots already loaded under the catalogue gate.

    Args:
        snapshots (list[Snapshot]): Published snapshots from the current read.
        settings (SnapshotSettings): Settings that select the backup directory.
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
    backup_path = settings.backup_path
    if backup_path is not None:
        try:
            backup_path.stat()
            backups = list_backups(backup_path)
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as error:
            logger.warning(f"Cannot list backups in '{backup_path}': {error}")
            backups = None
    return SnapshotCatalogueView(snapshots, statistics, backups)
