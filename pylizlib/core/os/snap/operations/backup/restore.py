"""Execute snapshot-tree and associated-directory restore plans with crash recovery."""

from __future__ import annotations

import shutil
import tempfile
from collections.abc import Callable, Mapping
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import BackupType, SnapshotBackupInfo, SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.archives import SnapshotLookup
from pylizlib.core.os.snap.operations.backup.associations import association_identities
from pylizlib.core.os.snap.operations.backup.inspection import BackupArchiveInspector, _ArchiveMetadata
from pylizlib.core.os.snap.operations.backup.planning import AssociationRestoreTask, RestorePlanner
from pylizlib.core.os.snap.operations.backup_names import parse_backup_filename
from pylizlib.core.os.snap.operations.destinations import validate_associations_outside_backups, validate_backup_separation, validate_destructive_destinations
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.archives import ZipArchivePreflight, extract_zip, validate_zip_archive
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.paths import assert_no_operational_storage, get_snapshot_path
from pylizlib.core.os.snap.storage.publication import publish_snapshot_tree, validate_staged_snapshot_tree
from pylizlib.core.os.snap.storage.recovery.models import ReplacementEntry
from pylizlib.core.os.snap.storage.recovery.swaps import publish_replacements
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal, recover_pending_transactions
from pylizlib.core.os.snap.storage.tree import assert_no_symlinks, iter_tree_entries_strict


def _validate_restore_paths(source: Path, staged: Path) -> None:
    """Check that copying to the target volume retained every archived name.

    Args:
        source (Path): Extracted archive tree.
        staged (Path): Private copy on the target volume.

    Returns:
        None: Both trees contain the same relative paths.
    """
    expected = {path.relative_to(source).as_posix() for path in iter_tree_entries_strict(source)}
    actual = {path.relative_to(staged).as_posix() for path in iter_tree_entries_strict(staged)}
    if actual != expected:
        raise ValueError(f"Restore staging changed archived paths on the target volume: {sorted(expected - actual)[:5]}.")


class SnapshotTreeRestorer:
    """Verify and publish the stored tree of an SD backup.

    Attributes:
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
    """

    def __init__(self, path_catalogue: Path, settings: SnapshotSettings):
        """Bind snapshot-tree publication policy.

        Args:
            path_catalogue (Path): Catalogue root retained by this collaborator.
            settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.

        Returns:
            None: No return value.
        """
        self.path_catalogue = path_catalogue
        self.settings = settings

    @coordinated("path_catalogue")
    def restore(self, temp_dir_path: Path, metadata: _ArchiveMetadata, *, archive_path: Path | None = None) -> None:
        """Replace a complete snapshot root after checking its embedded identity and associations.

        Args:
            temp_dir_path (Path): Extraction root owned by the surrounding temporary-directory context.
            metadata (_ArchiveMetadata): Validated archive interpretation or staged JSON names used by this operation.
            archive_path (Path | None): Input ZIP to keep outside the replaced snapshot tree.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
            OSError: Staging validation or publication fails; the cause identifies missing data, integrity mismatch
                or the underlying filesystem failure. The previous snapshot is retained before commit.
        """
        assert_no_operational_storage(temp_dir_path)
        json_path = temp_dir_path / self.settings.json_filename
        if not json_path.is_file():
            raise ValueError(f"Snapshot-directory backup does not contain '{self.settings.json_filename}'.")

        restored_snapshot = SnapshotSerializer.from_json(json_path)
        if metadata.info.snapshot_id is not None and restored_snapshot.id != metadata.info.snapshot_id:
            raise ValueError("Snapshot-directory JSON ID does not match the archive metadata.")
        if metadata.associations is not None:
            archived_associations = association_identities(metadata.associations)
            snapshot_associations = association_identities(restored_snapshot.directories)
            if archived_associations != snapshot_associations:
                raise ValueError("Snapshot-directory associations do not match the archive metadata.")
        destination = get_snapshot_path(restored_snapshot.id, self.path_catalogue)
        validate_backup_separation([destination], self.settings.backup_path, archive_path=archive_path)
        validate_associations_outside_backups(restored_snapshot, self.settings.backup_path)
        if metadata.manifest_name is not None:
            (temp_dir_path / metadata.manifest_name).unlink(missing_ok=True)

        def validate_restore(staged_path: Path) -> None:
            """Verify the actual staged copy before moving the previous snapshot.

            Args:
                staged_path (Path): Complete private snapshot copy selected for publication.

            Returns:
                None: When identity, association completeness and recorded integrity all agree.

            Raises:
                ValueError: The staged associations differ from the validated archive metadata.
                FileNotFoundError: A declared association is missing.
                SnapshotIntegrityError: Staged association content differs from its recorded manifest.
            """
            _validate_restore_paths(temp_dir_path, staged_path)
            actual = validate_staged_snapshot_tree(staged_path, restored_snapshot.id, self.settings.json_filename)
            if association_identities(actual.directories) != association_identities(restored_snapshot.directories):
                raise ValueError("Staged snapshot associations changed while copying the backup.")
            validate_backup_separation([destination], self.settings.backup_path, archive_path=archive_path)

        try:
            publish_snapshot_tree(
                temp_dir_path,
                restored_snapshot.id,
                self.path_catalogue,
                replace_existing=True,
                prepare_staging=validate_restore,
                copy_strategy=self.settings.copy_strategy,
                operation="Snapshot-directory restore",
            )
        except Exception as e:
            logger.error(f"Failed to restore snapshot directory: {e}. Rolling back.")
            raise IOError(f"Failed to restore snapshot directory: {e}") from e


class AssociationRestorer:
    """Stage every AD copy before publishing targets under the existing journal.

    Attributes:
        planner (RestorePlanner): Restore planner owning current settings, catalogue scope and legacy metadata
            lookup.
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
    """

    def __init__(self, planner: RestorePlanner):
        """Reuse the planner's current settings, lookup and catalogue scope.

        Args:
            planner (RestorePlanner): Restore planner owning current settings, catalogue scope and legacy metadata
                lookup.

        Returns:
            None: No return value.
        """
        self.planner = planner
        self.path_catalogue = planner.path_catalogue
        self.settings = planner.settings

    @coordinated("path_catalogue")
    def restore(
        self,
        metadata: _ArchiveMetadata,
        temp_dir_path: Path,
        destination_mapping: Mapping[str, str | Path] | None = None,
        *,
        archive_path: Path | None = None,
    ) -> None:
        """Revalidate extracted AD contents and execute the resulting plan.

        Args:
            metadata (_ArchiveMetadata): Validated archive interpretation or staged JSON names used by this operation.
            temp_dir_path (Path): Extraction root owned by the surrounding temporary-directory context.
            destination_mapping (Mapping[str, str | Path] | None): Overrides keyed by stable folder_id; unmapped AD
                associations retain their archived source paths.
            archive_path (Path | None): Input ZIP to keep outside the restored directories.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        associations, origin_os = self.planner.associations_from(metadata)
        tasks = self.planner.build(temp_dir_path, associations, destination_mapping, metadata.manifest_name, origin_os)
        self.execute(tasks, archive_path=archive_path)

    @coordinated("path_catalogue")
    def execute(self, tasks: list[AssociationRestoreTask], *, archive_path: Path | None = None) -> None:
        """Persist recovery paths, stage every copy, publish, then finalize.

        Args:
            tasks (list[AssociationRestoreTask]): Complete AD restore plan with distinct extracted source, sibling
                staging, target and backup paths.
            archive_path (Path | None): Input ZIP to keep outside the restored directories.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.

        Notes:
            Every owned path is journaled before copying. All copies finish before the first destination swap. Failure
            follows the existing rollback decision, while final cleanup runs only after committed state.
        """
        journal = SnapshotTransactionJournal.begin(self.path_catalogue, "restore_associations_manifest", {"entries": []})

        # Journal all owned paths before creating the first staging copy.
        try:
            entries: list[ReplacementEntry] = [
                {"folder_id": task.folder_id, "stage": task.staged_dir.as_posix(), "destination": task.destination.as_posix(), "backup": task.backup_dest.as_posix(), "had_original": task.had_original}
                for task in tasks
            ]
            journal.update_payload(entries=entries)

            # Complete every copy before making the first target visible.
            report_phase(SnapshotOperationPhase.COPYING)
            self._stage_copies(tasks)
            validate_destructive_destinations(
                [(task.folder_id, task.destination) for task in tasks],
                catalogue_path=self.path_catalogue,
                origin_os=None,
                operation="publish restored associations",
                backup_path=self.settings.backup_path,
                archive_path=archive_path,
            )
            publish_replacements(journal)

            # Preserve the two existing durable decisions before cleanup.
            journal.set_state("commit_decided")
            journal.set_state("committed")
        except Exception as e:
            logger.error(f"Failed to restore associated directories: {e}. Rolling back.")
            try:
                journal.decide_rollback()
            except Exception as rollback_error:
                e.add_note(f"Persistent recovery journal retained at '{journal.path}': {rollback_error}")
            raise IOError(f"Failed to restore associated directories: {e}") from e

        journal.finalize([path for task in tasks for path in (task.backup_dest, task.staged_dir)], "Associated-directories restore")

    def _stage_copies(self, tasks: list[AssociationRestoreTask]) -> None:
        """Copy validated extracted roots to their target-volume staging siblings.

        Args:
            tasks (list[AssociationRestoreTask]): Complete AD restore plan with distinct extracted source, sibling
                staging, target and backup paths.

        Returns:
            None: No return value.
        """
        for task in tasks:
            assert_no_symlinks(task.extracted_dir)
            self.settings.copy_strategy.copy_directory(task.extracted_dir, task.staged_dir)
            _validate_restore_paths(task.extracted_dir, task.staged_dir)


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
    def restore(self, backup_zip_path: Path, destination_mapping: Mapping[str, str | Path] | None) -> None:
        """Validate, extract and dispatch one archive, with optional AD remapping.

        Args:
            backup_zip_path (Path): Backup archive path; embedded metadata takes precedence over legacy filename
                hints.
            destination_mapping (Mapping[str, str | Path] | None): Overrides keyed by stable folder_id; unmapped AD
                associations retain their archived source paths.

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

        preflight = validate_zip_archive(
            backup_zip_path,
            max_entries=self.settings.max_archive_entries,
            max_uncompressed_bytes=self.settings.max_archive_uncompressed_bytes,
        )
        metadata = self.inspector.read(backup_zip_path)
        info = metadata.info
        if info.backup_type is None:
            raise ValueError("Could not recognize backup type from archive metadata or legacy filename.")
        if info.backup_type == BackupType.SNAPSHOT_DIRECTORY and destination_mapping is not None:
            raise ValueError("Destination remapping is only supported for associated-directories backups.")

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

            if info.backup_type == BackupType.SNAPSHOT_DIRECTORY:
                self.tree_restorer.restore(temp_dir_path, metadata, archive_path=backup_zip_path)
            else:
                self.association_restorer.restore(metadata, temp_dir_path, destination_mapping, archive_path=backup_zip_path)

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
