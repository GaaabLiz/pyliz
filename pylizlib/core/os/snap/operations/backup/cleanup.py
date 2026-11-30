"""Build and apply confirmed selections of managed backup files."""

import stat
from collections.abc import Callable
from pathlib import Path

from pylizlib.core.os.snap.domain import BackupType, SnapshotBackupCleanupPlan, SnapshotBackupInfo
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_detail, report_phase, report_progress
from pylizlib.core.os.snap.operations.backup.inventory import is_backup_archive


def _backup_identity(path: Path) -> tuple[int, ...] | None:
    """Record a regular archive's identity without following symbolic links.

    Args:
        path (Path): Candidate archive in the configured backup directory.

    Returns:
        tuple[int, ...] | None: Device, inode, size and change markers, or None for a missing or nonregular entry.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def build_backup_cleanup_plan(
    catalogue_path: Path,
    backup_path: Path | None,
    list_backups: Callable[[Path], list[SnapshotBackupInfo]],
) -> SnapshotBackupCleanupPlan:
    """Select managed backup archives and record their identities under catalogue access.

    Args:
        catalogue_path (Path): Catalogue used for the cleanup confirmation.
        backup_path (Path | None): Configured backup directory, if any.
        list_backups (Callable[[Path], list[SnapshotBackupInfo]]): Inventory reader with current archive settings.

    Returns:
        SnapshotBackupCleanupPlan: Ordered backup identities bound to the resolved catalogue and backup paths.
    """
    directory = backup_path.resolve() if backup_path is not None else None
    archives = []
    if directory is not None:
        try:
            directory.stat()
        except FileNotFoundError:
            pass
        else:
            for backup in list_backups(directory):
                if backup.is_export or backup.backup_type not in (BackupType.ASSOCIATED_DIRECTORIES, BackupType.SNAPSHOT_DIRECTORY):
                    continue
                identity = _backup_identity(backup.path)
                if identity is not None:
                    archives.append((backup.path, identity))
    return SnapshotBackupCleanupPlan(catalogue_path.resolve(), directory, tuple(archives))


def apply_backup_cleanup_plan(
    catalogue_path: Path,
    backup_path: Path | None,
    plan: SnapshotBackupCleanupPlan,
    delete_backup: Callable[[Path], None],
) -> int:
    """Check every approved archive before deleting any of them under catalogue access.

    Args:
        catalogue_path (Path): Catalogue selected for cleanup.
        backup_path (Path | None): Currently configured backup directory.
        plan (SnapshotBackupCleanupPlan): Cleanup selection approved by the caller.
        delete_backup (Callable[[Path], None]): Deletion operation for an individual archive.

    Returns:
        int: Number of approved archives removed.

    Raises:
        ValueError: The catalogue, backup directory or an approved file has changed.
    """
    directory = backup_path.resolve() if backup_path is not None else None
    if plan.catalogue_path != catalogue_path.resolve() or plan.directory != directory:
        raise ValueError("The catalogue or backup folder changed. Review the backup list and try again.")
    for path, identity in plan.archives:
        if path.parent != directory or _backup_identity(path) != identity:
            raise ValueError(f"Backup '{path.name}' changed or is missing. Review the backup list and try again.")

    report_phase(SnapshotOperationPhase.PUBLISHING)
    for index, (path, _) in enumerate(plan.archives, start=1):
        report_detail(path.name)
        delete_backup(path)
        report_progress(100 * index // len(plan.archives))
    return len(plan.archives)


def delete_backup_archive(path: Path) -> None:
    """Remove an individual file recognized as a ZIP under catalogue access.

    Args:
        path (Path): Explicit archive path selected for deletion.

    Returns:
        None: The archive was unlinked.

    Raises:
        ValueError: The path is absent or does not identify a ZIP file.
        OSError: The file could not be unlinked.
    """
    if not is_backup_archive(path):
        raise ValueError(f"Provided path '{path}' is not a valid backup file.")
    path.unlink()
