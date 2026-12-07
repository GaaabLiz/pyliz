"""List, count and remove backup archives."""

import stat
import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

from send2trash import send2trash

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import BackupType, SnapshotBackupCleanupPlan, SnapshotBackupInfo, SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_detail, report_phase, report_progress
from pylizlib.core.os.snap.storage.archives import validate_zip_archive


def is_backup_archive(path: Path) -> bool:
    """Recognize a ZIP file by content, independent of the file's extension.

    Args:
        path (Path): File to check for the backup inventory or explicit deletion.

    Returns:
        bool: Whether the path is a file recognized as a ZIP archive.
    """
    return path.is_file() and zipfile.is_zipfile(path)


def _iter_backup_archives(directory: Path) -> Iterator[Path]:
    """Yield recognized ZIPs directly inside the selected directory.

    Args:
        directory (Path): Directory containing the archives.

    Yields:
        Path: One discovered backup archive.
    """
    for path in directory.iterdir():
        if is_backup_archive(path):
            yield path


def list_backup_info(directory: Path, settings: SnapshotSettings, read_info: Callable[[Path], SnapshotBackupInfo]) -> list[SnapshotBackupInfo]:
    """List backup metadata, sorting by date with unknown dates last.

    Args:
        directory (Path): Existing directory to scan.
        settings (SnapshotSettings): Current archive member and size limits.
        read_info (Callable[[Path], SnapshotBackupInfo]): Reader for embedded metadata and legacy filename hints.

    Returns:
        list[SnapshotBackupInfo]: Recognized archives ordered by newest date and then descending filename.

    Raises:
        ValueError: The provided directory is missing or is not a directory.
    """
    if not directory.exists() or not directory.is_dir():
        raise ValueError(f"Provided backup directory '{directory}' is not a valid folder.")

    logger.debug("Scanning snapshot backup directory=%s", directory)
    backups: list[SnapshotBackupInfo] = []
    for path in _iter_backup_archives(directory):
        try:
            validate_zip_archive(
                path,
                max_entries=settings.max_archive_entries,
                max_uncompressed_bytes=settings.max_archive_uncompressed_bytes,
            )
            backups.append(read_info(path))
        except Exception as error:
            logger.warning(f"Could not read embedded backup metadata from '{path}': {error}")
            backups.append(SnapshotBackupInfo(path, path.name, None, None, "", None, False))

    ordered = sorted(
        backups,
        key=lambda backup: (backup.created_at is not None, backup.created_at or datetime.min, backup.file_name),
        reverse=True,
    )
    logger.debug("Scanned snapshot backup directory=%s archives=%s unreadable=%s", directory, len(ordered), sum(backup.snapshot_id is None or backup.backup_type is None for backup in ordered))
    return ordered


def count_backup_archives(directory: Path | None) -> int:
    """Count recognized archives without opening archive members.

    Args:
        directory (Path | None): Configured backup directory, if any.

    Returns:
        int: Number of matching files, or zero when the directory is unset or missing.
    """
    if directory is None:
        logger.debug("Cannot count snapshot backups because no backup directory is configured.")
        return 0
    try:
        count = sum(1 for _ in _iter_backup_archives(directory))
        logger.debug("Counted snapshot backup archives directory=%s count=%s", directory, count)
        return count
    except FileNotFoundError:
        logger.debug("Snapshot backup directory does not exist: %s", directory)
        return 0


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
    plan = SnapshotBackupCleanupPlan(catalogue_path.resolve(), directory, tuple(archives))
    logger.debug("Planned managed backup cleanup catalogue=%s directory=%s archives=%s", plan.catalogue_path, plan.directory or "-", len(plan.archives))
    return plan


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
        logger.warning("Backup cleanup plan no longer matches catalogue=%s directory=%s", catalogue_path, directory or "-")
        raise ValueError("The catalogue or backup folder changed. Review the backup list and try again.")
    for path, identity in plan.archives:
        if path.parent != directory or _backup_identity(path) != identity:
            logger.warning("Confirmed backup changed or disappeared before cleanup: %s", path)
            raise ValueError(f"Backup '{path.name}' changed or is missing. Review the backup list and try again.")

    logger.info("Removing confirmed managed backups catalogue=%s directory=%s archives=%s", plan.catalogue_path, plan.directory or "-", len(plan.archives))
    report_phase(SnapshotOperationPhase.PUBLISHING)
    for index, (path, _) in enumerate(plan.archives, start=1):
        report_detail(path.name)
        try:
            delete_backup(path)
        except Exception:
            logger.exception("Failed to delete confirmed snapshot backup '%s'.", path)
            raise
        logger.info("Removed managed snapshot backup '%s'.", path)
        report_progress(100 * index // len(plan.archives))
    logger.info("Completed confirmed backup cleanup catalogue=%s removed=%s", plan.catalogue_path, len(plan.archives))
    return len(plan.archives)


def delete_backup_archive(path: Path, *, send_to_trash: bool = False) -> None:
    """Remove an individual file recognized as a ZIP under catalogue access.

    Args:
        path (Path): Explicit archive path selected for deletion.
        send_to_trash (bool): Move the archive to the system Trash instead of permanently deleting it.

    Returns:
        None: The archive was moved to Trash or permanently unlinked.

    Raises:
        TypeError: ``send_to_trash`` is not a boolean.
        ValueError: The path is absent or does not identify a ZIP file.
        OSError: The archive could not be moved to Trash or unlinked.
    """
    if type(send_to_trash) is not bool:
        raise TypeError("send_to_trash must be a boolean.")
    if not is_backup_archive(path):
        logger.warning("Refusing to delete path that is not a valid snapshot backup ZIP: %s", path)
        raise ValueError(f"Provided path '{path}' is not a valid backup file.")
    if send_to_trash:
        send2trash(str(path))
        logger.debug("Moved snapshot backup archive to Trash '%s'.", path)
    else:
        path.unlink()
        logger.debug("Deleted snapshot backup archive '%s'.", path)
