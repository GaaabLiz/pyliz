"""Preflight and extract a backup before dispatching to its restorer."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path
from zipfile import ZipFile

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import BackupType, SnapshotBackupInfo, SnapshotRestorePlan, SnapshotRestoreTarget, SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.backup.inspection import BackupArchiveInspector, _ArchiveMetadata
from pylizlib.core.os.snap.operations.backup.inventory import _backup_identity
from pylizlib.core.os.snap.operations.backup.names import parse_backup_filename
from pylizlib.core.os.snap.operations.backup.planning import RestorePlanner, SnapshotLookup
from pylizlib.core.os.snap.operations.backup.restore_targets import AssociationRestorer, SnapshotTreeRestorer
from pylizlib.core.os.snap.storage.archives import ZipArchivePreflight, extract_zip, validate_zip_archive
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.destinations import validate_backup_separation
from pylizlib.core.os.snap.storage.paths import get_snapshot_path
from pylizlib.core.os.snap.storage.transactions import recover_pending_transactions


class BackupRestorer:
    """Coordinate preflight, temporary-volume choice, extraction and AD/SD dispatch.

    Attributes:
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
        planner (RestorePlanner): Restore planner owning current settings, catalogue scope and legacy metadata
            lookup.
        inspector (BackupArchiveInspector): Backup-format inspector preserving modern/legacy precedence.
        tree_restorer (SnapshotTreeRestorer): SD stored-tree publication coordinator.
        association_restorer (AssociationRestorer): AD staging/publication coordinator using the shared
            destination planner.
        extractor (Callable): Extraction hook accepting the configured ZIP limits and additional byte
            requirements.
    """

    def __init__(
        self, path_catalogue: Path, settings: SnapshotSettings, lookup: SnapshotLookup, parse_info: Callable[[Path], SnapshotBackupInfo] = parse_backup_filename, *, extractor: Callable = extract_zip
    ):
        """Bind collaborators while retaining the caller's parser and extraction hooks.

        Args:
            path_catalogue (Path): Catalogue root retained by this collaborator.
            settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
            lookup (SnapshotLookup): Catalogue lookup capability used when legacy archive metadata needs a persisted
                snapshot.
            parse_info (Callable[[Path], SnapshotBackupInfo]): Legacy filename parser hook; embedded metadata
                overrides filename identity and type.
            extractor (Callable): Extraction hook accepting the configured ZIP limits and additional byte
                requirements.

        Returns:
            None: No return value.
        """
        self.path_catalogue = path_catalogue
        self.settings = settings
        self.planner = RestorePlanner(path_catalogue, settings, lookup)
        self.inspector = BackupArchiveInspector(settings, parse_info)
        self.tree_restorer = SnapshotTreeRestorer(path_catalogue, settings)
        self.association_restorer = AssociationRestorer(self.planner)
        self.extractor = extractor

    @coordinated("path_catalogue")
    def get_plan(self, archive_path: Path, alternative_directory: Path | None) -> SnapshotRestorePlan:
        """Inspect the archive and identify the visible changes without extracting it.

        Args:
            archive_path (Path): Path to the backup ZIP.
            alternative_directory (Path | None): Existing parent for alternative recovery destinations.

        Returns:
            SnapshotRestorePlan: Validated restore preview.
        """
        recover_pending_transactions(self.path_catalogue)
        archive_path = archive_path.absolute()
        identity = _backup_identity(archive_path)
        if identity is None:
            raise ValueError(f"Backup archive '{archive_path}' is not a regular file.")
        self._preflight(archive_path)
        metadata = self.inspector.read(archive_path)
        plan = self._build_plan(archive_path, identity, metadata, alternative_directory)
        self._check_archive(plan)
        return plan

    def _build_plan(self, archive_path: Path, identity: tuple[int, ...], metadata: _ArchiveMetadata, alternative_directory: Path | None) -> SnapshotRestorePlan:
        """Collect the archived version and the validated destination identities.

        Args:
            archive_path (Path): Path to the backup ZIP.
            identity (tuple[int, ...]): Filesystem identity observed during preview.
            metadata (_ArchiveMetadata): Archive metadata selected by the inspector.
            alternative_directory (Path | None): Existing parent for alternative recovery destinations.

        Returns:
            SnapshotRestorePlan: Validated restore preview.
        """
        info = metadata.info
        if info.backup_type is None or not info.snapshot_id:
            raise ValueError("Could not recognize the backup type or snapshot ID.")
        name = version = None
        if info.backup_type == BackupType.SNAPSHOT_DIRECTORY:
            if alternative_directory is not None:
                raise ValueError("Only associated-directories backups can be restored to another directory.")
            with ZipFile(archive_path) as archive:
                data = self.inspector._read_json_member(archive, self.settings.json_filename, "Snapshot-directory metadata")
            if not isinstance(data, dict) or data.get("id") != info.snapshot_id:
                raise ValueError("Snapshot-directory JSON ID does not match the archive metadata.")
            name = data.get("name")
            version = data.get("date_last_modified") or data.get("date_modified") or data.get("date_created")
            path = get_snapshot_path(info.snapshot_id, self.path_catalogue).absolute()
            validate_backup_separation([path], self.settings.backup_path, archive_path=archive_path)
            targets = (SnapshotRestoreTarget(path, self._target_identity(path)),)
        else:
            associations, origin_os = self.planner.associations_from(metadata)
            if not associations:
                raise ValueError("No associated directories were found in the backup archive.")
            mapping = None
            if alternative_directory is not None:
                if not alternative_directory.is_absolute() or not alternative_directory.is_dir():
                    raise ValueError("Choose an existing absolute directory for the recovered folders.")
                mapping = {association.folder_id: alternative_directory / association.directory_name for association in associations}
            else:
                mapping = self.planner.client_mapping(info.snapshot_id, associations)
            destinations = self.planner.resolve_destinations(associations, mapping, origin_os, archive_path=archive_path)
            targets = tuple(
                SnapshotRestoreTarget(path, self._target_identity(path), association.original_path, association.folder_id) for association, path in zip(associations, destinations, strict=True)
            )
            if alternative_directory is not None and any(target.replaces_existing for target in targets):
                raise ValueError("The recovery directory already contains a destination. Choose another directory.")
        for target in targets:
            if not target.path.parent.is_dir():
                raise FileNotFoundError(f"Parent directory for restore destination '{target.path}' does not exist.")
        return SnapshotRestorePlan(
            self.path_catalogue.absolute(),
            archive_path,
            identity,
            info.backup_type,
            info.snapshot_id,
            info.created_at,
            name if isinstance(name, str) else None,
            version if isinstance(version, str) else None,
            targets,
            alternative_directory,
            self.settings.backup_path,
        )

    @staticmethod
    def _target_identity(path: Path) -> tuple[int, ...] | None:
        """Capture a destination directory entry without following a link.

        Args:
            path (Path): Destination path to inspect.

        Returns:
            tuple[int, ...] | None: Filesystem identity, or None if absent.
        """
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino, info.st_mode, info.st_mtime_ns, info.st_ctime_ns

    @staticmethod
    def _check_archive(plan: SnapshotRestorePlan) -> None:
        """Reject an archive replaced or modified after preview.

        Args:
            plan (SnapshotRestorePlan): Previously accepted restore preview.

        Returns:
            None: The operation completes without a return value.
        """
        if _backup_identity(plan.archive_path) != plan.archive_identity:
            raise ValueError("The backup archive changed. Review the restore preview again.")

    def _check_targets(self, plan: SnapshotRestorePlan) -> None:
        """Recheck the archive and target identities immediately before publication.

        Args:
            plan (SnapshotRestorePlan): Previously accepted restore preview.

        Returns:
            None: The operation completes without a return value.
        """
        self._check_archive(plan)
        if self.settings.backup_path != plan.backup_directory or any(self._target_identity(target.path) != target.identity for target in plan.targets):
            raise ValueError("A restore destination or the backup folder changed. Review the restore preview again.")

    def _preflight(self, archive_path: Path) -> ZipArchivePreflight:
        """Apply the configured archive limits to both preview and execution.

        Args:
            archive_path (Path): Path to the backup ZIP.

        Returns:
            ZipArchivePreflight: Accepted archive member and expansion information.
        """
        return validate_zip_archive(
            archive_path,
            max_entries=self.settings.max_archive_entries,
            max_uncompressed_bytes=self.settings.max_archive_uncompressed_bytes,
        )

    @coordinated("path_catalogue")
    def restore(self, backup_zip_path: Path, destination_mapping: Mapping[str, str | Path] | None, *, expected_plan: SnapshotRestorePlan | None = None) -> None:
        """Validate, extract and dispatch one archive, with optional AD remapping.

        Args:
            backup_zip_path (Path): Backup archive path; embedded metadata takes precedence over legacy filename
                hints.
            destination_mapping (Mapping[str, str | Path] | None): Overrides keyed by stable folder_id; unmapped AD
                associations retain their archived source paths.
            expected_plan (SnapshotRestorePlan | None): Previously accepted preview to revalidate.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
            FileNotFoundError: A required source, stored association or metadata entry is absent.

        Notes:
            Preflight may use catalogue lookup for legacy metadata and selects extraction space before copying. AD
            policy is revalidated after extraction; destination mapping does not bypass originating-OS checks. SD
            mapping is rejected.
        """
        recover_pending_transactions(self.path_catalogue)
        if not backup_zip_path.is_file():
            raise ValueError(f"Provided path '{backup_zip_path}' is not a file.")

        if expected_plan is not None:
            self._check_archive(expected_plan)
        preflight = self._preflight(backup_zip_path)
        metadata = self.inspector.read(backup_zip_path)
        if expected_plan is not None:
            current_plan = self._build_plan(backup_zip_path, expected_plan.archive_identity, metadata, expected_plan.alternative_directory)
            if current_plan != expected_plan:
                raise ValueError("The archive or a restore destination changed. Review the restore preview again.")
            if expected_plan.alternative_directory is not None or (self.settings.client_state_directory is not None and expected_plan.backup_type == BackupType.ASSOCIATED_DIRECTORIES):
                destination_mapping = {target.folder_id: target.path for target in expected_plan.targets if target.folder_id is not None}
        info = metadata.info
        if info.backup_type is None:
            raise ValueError("Could not recognize backup type from archive metadata or legacy filename.")
        if info.backup_type == BackupType.SNAPSHOT_DIRECTORY and destination_mapping is not None:
            raise ValueError("Destination remapping is only supported for associated-directories backups.")

        if info.backup_type == BackupType.ASSOCIATED_DIRECTORIES and destination_mapping is None and self.settings.client_state_directory is not None:
            associations, _ = self.planner.associations_from(metadata)
            destination_mapping = self.planner.client_mapping(info.snapshot_id, associations)

        logger.info("Restoring backup snapshot=%s type=%s", info.snapshot_id, info.backup_type.name)
        temp_parent, restore_space_requirements = self._plan_extraction(backup_zip_path, preflight, metadata, destination_mapping)
        temp_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".archive_staging_", dir=temp_parent) as temp_dir:
            temp_dir_path = Path(temp_dir)
            report_phase(SnapshotOperationPhase.EXTRACTING)
            self.extractor(
                backup_zip_path,
                temp_dir_path,
                max_entries=self.settings.max_archive_entries,
                max_uncompressed_bytes=self.settings.max_archive_uncompressed_bytes,
                additional_space_requirements=restore_space_requirements,
            )

            def verify_preview() -> None:
                """Keep a confirmed restore tied to the preview during staging.

                Returns:
                    None: The operation completes without a return value.
                """
                if expected_plan is not None:
                    self._check_targets(expected_plan)

            verify_preview()
            if info.backup_type == BackupType.SNAPSHOT_DIRECTORY:
                self.tree_restorer.restore(temp_dir_path, metadata, archive_path=backup_zip_path, before_publish=verify_preview)
            else:
                self.association_restorer.restore(metadata, temp_dir_path, destination_mapping, archive_path=backup_zip_path, before_publish=verify_preview)

        logger.info("Restored backup snapshot=%s type=%s", info.snapshot_id, info.backup_type.name)

    def _plan_extraction(
        self,
        archive_path: Path,
        preflight: ZipArchivePreflight,
        metadata: _ArchiveMetadata,
        destination_mapping: Mapping[str, str | Path] | None,
    ) -> tuple[Path, list[tuple[Path, int]]]:
        """Select the extraction directory and budget for copies on the destination volumes.

        Args:
            archive_path (Path): Input ZIP to keep outside the resolved destinations.
            preflight (ZipArchivePreflight): Validated member sizes, grouped by archive root.
            metadata (_ArchiveMetadata): Recognized backup type and association metadata.
            destination_mapping (Mapping[str, str | Path] | None): Optional AD destination overrides keyed by folder_id.

        Returns:
            tuple[Path, list[tuple[Path, int]]]: Extraction parent and additional staging bytes by destination parent.

        Raises:
            FileNotFoundError: A resolved destination has no existing parent directory.
        """
        destinations = []
        space_requirements = []
        if metadata.info.backup_type == BackupType.ASSOCIATED_DIRECTORIES:
            associations, origin_os = self.planner.associations_from(metadata)
            destinations = self.planner.resolve_destinations(associations, destination_mapping, origin_os, archive_path=archive_path)
            for association, destination in zip(associations, destinations, strict=True):
                if not destination.parent.is_dir():
                    raise FileNotFoundError(f"Parent directory for restore destination '{destination}' does not exist.")
                required_bytes = preflight.bytes_by_root.get(association.directory_name, 0)
                space_requirements.append((destination.parent, required_bytes))
        else:
            space_requirements.append((self.path_catalogue, preflight.uncompressed_bytes))

        temp_parent = self.settings.archive_temp_directory
        if temp_parent is None and destinations:
            temp_parent = max((destination.parent for destination in destinations), key=lambda path: shutil.disk_usage(path).free)
        if temp_parent is None:
            temp_parent = self.path_catalogue
        return temp_parent, space_requirements
