"""Snapshot backup creation and catalogue restore operations."""

from collections.abc import Callable, Mapping
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import SnapshotBackupCleanupPlan, SnapshotBackupInfo, SnapshotRestorePlan, SnapshotSettings
from pylizlib.core.os.snap.operations.backup.creation import SnapshotArchiveService as SnapshotArchiveService
from pylizlib.core.os.snap.operations.backup.inspection import BackupArchiveInspector, _ArchiveMetadata
from pylizlib.core.os.snap.operations.backup.inventory import apply_backup_cleanup_plan, build_backup_cleanup_plan, count_backup_archives, delete_backup_archive, list_backup_info
from pylizlib.core.os.snap.operations.backup.names import parse_backup_filename
from pylizlib.core.os.snap.operations.backup.planning import SnapshotLookup
from pylizlib.core.os.snap.operations.backup.restore import BackupRestorer
from pylizlib.core.os.snap.storage.archives import extract_zip
from pylizlib.core.os.snap.storage.coordination import coordinated


class CatalogueBackupService:
    """List, remove and restore backups without importing the catalogue facade.

    Attributes:
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
        lookup (SnapshotLookup): Catalogue lookup capability used when legacy archive metadata needs a persisted
            snapshot.
        parse_info (Callable[[Path], SnapshotBackupInfo]): Legacy filename parser hook; embedded metadata
            overrides filename identity and type.
    """

    def __init__(self, path_catalogue: Path, settings: SnapshotSettings, lookup: SnapshotLookup, parse_info: Callable[[Path], SnapshotBackupInfo] = parse_backup_filename):
        """Capture current paths/settings and preserve the facade's parser hook.

        Args:
            path_catalogue (Path): Catalogue root retained by this collaborator.
            settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
            lookup (SnapshotLookup): Catalogue lookup capability used when legacy archive metadata needs a persisted
                snapshot.
            parse_info (Callable[[Path], SnapshotBackupInfo]): Legacy filename parser hook; embedded metadata
                overrides filename identity and type.

        Returns:
            None: No return value.
        """
        self.path_catalogue = path_catalogue
        self.settings = settings
        self.lookup = lookup
        self.parse_info = parse_info

    def list_backups(self, backup_dir: Path) -> list[SnapshotBackupInfo]:
        """List every file recognized as a ZIP archive, regardless of its filename suffix.

        Args:
            backup_dir (Path): Folder containing backup archives.

        Returns:
            list[SnapshotBackupInfo]: A list of archive metadata entries sorted by date (newest first).

        Raises:
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
        """
        logger.debug("Listing snapshot backups directory=%s", backup_dir)
        backups = list_backup_info(backup_dir, self.settings, lambda path: self._read_archive_metadata(path).info)
        logger.debug("Listed snapshot backups directory=%s archives=%s", backup_dir, len(backups))
        return backups

    def count_backups(self) -> int:
        """Count the configured backup directory's ZIP files without parsing their entries.

        Returns:
            int: Number of recognized archives, or zero when the backup directory is unset or missing.
        """
        count = count_backup_archives(self.settings.backup_path)
        logger.debug("Counted snapshot backups directory=%s archives=%s", self.settings.backup_path or "-", count)
        return count

    @coordinated("path_catalogue")
    def restore_backup(self, backup_zip_path: Path):
        """Restores a backup using the archive manifest, with filename fallback for legacy ZIPs.

        Snapshot-directory archives restore the stored tree into the catalogue.
        Associated-directory archives restore their captured association paths.

        Args:
            backup_zip_path (Path): Path of the backup .zip archive.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the archive is invalid, its embedded metadata is not supported, or the restore cannot be
                performed.
            SnapshotIncompleteError: If any expected associated directory is missing from an associated-directories
                archive. Inspect ``missing_folders``.
            IOError: If extraction fails.
        """
        self._restore_backup(backup_zip_path, None)

    @coordinated("path_catalogue")
    def restore_backup_with_mapping(self, backup_zip_path: Path, destination_mapping: Mapping[str, str | Path]) -> None:
        """Restore an AD archive while overriding destinations by association ID.

        The mapping is keyed by the persistent ``folder_id`` recorded in the
        archive manifest. Unmapped associations retain their archived origin
        path. Legacy AD archives can be mapped when their snapshot metadata is
        still present in the catalogue. Mapping is not supported for snapshot-
        directory archives, regardless of their filename.

        Args:
            backup_zip_path (Path): Backup archive path; embedded metadata takes precedence over legacy filename
                hints.
            destination_mapping (Mapping[str, str | Path]): Overrides keyed by stable folder_id; unmapped AD
                associations retain their archived source paths.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            TypeError: An argument or mutable model field has a type rejected by this contract.

        Notes:
            Mapping is AD-only and keyed by stable IDs. Unknown IDs are rejected, unmapped IDs retain their origin,
            and origin-OS checks still apply. Archives missing standalone association/origin information require
            catalogue lookup.
        """
        if not isinstance(destination_mapping, Mapping):
            raise TypeError("Destination mapping must be a mapping of folder IDs to paths.")
        self._restore_backup(backup_zip_path, destination_mapping)

    def get_restore_plan(self, backup_zip_path: Path, *, alternative_directory: Path | None = None) -> SnapshotRestorePlan:
        """Prepare a preview through the same restorer used for execution.

        Args:
            backup_zip_path (Path): Path to the backup ZIP.
            alternative_directory (Path | None): Existing parent for alternative recovery destinations.

        Returns:
            SnapshotRestorePlan: Validated restore preview.
        """
        return self._restorer().get_plan(backup_zip_path, alternative_directory)

    def restore_backup_from_plan(self, plan: SnapshotRestorePlan) -> None:
        """Recheck a confirmed plan and apply it under the catalogue gate.

        Args:
            plan (SnapshotRestorePlan): Previously accepted restore preview.

        Returns:
            None: The operation completes without a return value.
        """
        self._restorer().restore(plan.archive_path, None, expected_plan=plan)

    def _restorer(self) -> BackupRestorer:
        """Bind the archive inspector and configured extraction adapter.

        Returns:
            BackupRestorer: Restorer configured for the current catalogue.
        """
        return BackupRestorer(self.path_catalogue, self.settings, self.lookup, self.parse_info, extractor=extract_zip)

    def _restore_backup(self, backup_zip_path: Path, destination_mapping: Mapping[str, str | Path] | None) -> None:
        """Delegate restore while preserving parser and extraction hooks.

        Args:
            backup_zip_path (Path): Backup archive path; embedded metadata takes precedence over legacy filename
                hints.
            destination_mapping (Mapping[str, str | Path] | None): Overrides keyed by stable folder_id; unmapped AD
                associations retain their archived source paths.

        Returns:
            None: No return value.
        """
        self._restorer().restore(backup_zip_path, destination_mapping)

    def get_cleanup_plan(self) -> SnapshotBackupCleanupPlan:
        """Capture managed archives from the configured directory under catalogue access.

        Returns:
            SnapshotBackupCleanupPlan: Exact archives and identities available for confirmation.
        """
        return build_backup_cleanup_plan(self.path_catalogue, self.settings.backup_path, self.list_backups)

    def clear_confirmed_backups(self, plan: SnapshotBackupCleanupPlan) -> int:
        """Validate every approved archive before deleting any of them under catalogue access.

        Args:
            plan (SnapshotBackupCleanupPlan): Cleanup selection approved by the caller.

        Returns:
            int: Number of approved archives removed.

        Raises:
            ValueError: The catalogue, backup directory or an approved file has changed.
        """
        return apply_backup_cleanup_plan(self.path_catalogue, self.settings.backup_path, plan, self.delete_backup)

    @coordinated("path_catalogue")
    def delete_backup(self, backup_zip_path: Path):
        """Deletes a backup archive from the filesystem.

        Args:
            backup_zip_path (Path): Path of the backup .zip archive to delete.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the path is absent or is not recognized as a valid ZIP archive.
            OSError: If moving the archive to Trash or unlinking it fails.
        """
        delete_backup_archive(backup_zip_path, send_to_trash=self.settings.backup_delete_to_trash)

    def _read_archive_metadata(self, backup_zip_path: Path) -> _ArchiveMetadata:
        """Inspect embedded identity and format without extracting the archive.

        Args:
            backup_zip_path (Path): Backup archive path; embedded metadata takes precedence over legacy filename
                hints.

        Returns:
            _ArchiveMetadata: Recognized archive identity and association/origin metadata, using modern-first
                precedence and legacy fallback.
        """
        return BackupArchiveInspector(self.settings, self.parse_info).read(backup_zip_path)
