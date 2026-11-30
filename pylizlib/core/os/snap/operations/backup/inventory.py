"""Recognize backup ZIPs and read the metadata shown in catalogue listings."""

import zipfile
from collections.abc import Callable, Iterator
from datetime import datetime
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import SnapshotBackupInfo, SnapshotSettings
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

    return sorted(
        backups,
        key=lambda backup: (backup.created_at is not None, backup.created_at or datetime.min, backup.file_name),
        reverse=True,
    )


def count_backup_archives(directory: Path | None) -> int:
    """Count recognized archives without opening archive members.

    Args:
        directory (Path | None): Configured backup directory, if any.

    Returns:
        int: Number of matching files, or zero when the directory is unset or missing.
    """
    if directory is None:
        return 0
    try:
        return sum(1 for _ in _iter_backup_archives(directory))
    except FileNotFoundError:
        return 0
