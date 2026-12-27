"""Restore associated directories and stored snapshot trees."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.tree import require_no_excluded_source_directories
from pylizlib.core.os.snap.domain import SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.backup.inspection import _ArchiveMetadata
from pylizlib.core.os.snap.operations.backup.planning import AssociationRestoreTask, RestorePlanner
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.archives.contents import validate_staged_restore_paths
from pylizlib.core.os.snap.storage.archives.manifest import association_identities
from pylizlib.core.os.snap.storage.client_state import client_identity, local_restore_scope
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.destinations import validate_associations_outside_backups, validate_backup_separation, validate_destructive_destinations
from pylizlib.core.os.snap.storage.journal.models import ReplacementEntry
from pylizlib.core.os.snap.storage.journal.recovery import SnapshotRecoveryService
from pylizlib.core.os.snap.storage.journal.swaps import publish_replacements
from pylizlib.core.os.snap.storage.paths import assert_no_operational_storage, get_snapshot_path
from pylizlib.core.os.snap.storage.publication import publish_snapshot_tree, validate_staged_snapshot_tree
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal
from pylizlib.core.os.snap.storage.tree import assert_no_symlinks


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
        before_publish: Callable[[], None] | None = None,
    ) -> None:
        """Revalidate extracted AD contents and execute the resulting plan.

        Args:
            metadata (_ArchiveMetadata): Backup identity and embedded association metadata.
            temp_dir_path (Path): Extraction root owned by the surrounding temporary-directory context.
            destination_mapping (Mapping[str, str | Path] | None): Overrides keyed by stable folder_id; unmapped AD
                associations retain their archived source paths.
            archive_path (Path | None): Input ZIP to keep outside the restored directories.
            before_publish (Callable[[], None] | None): Optional verification callback before changing destinations.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        associations, origin_os = self.planner.associations_from(metadata)
        tasks = self.planner.build(temp_dir_path, associations, destination_mapping, metadata.manifest_name, origin_os)
        snapshot_id = metadata.info.snapshot_id
        if not snapshot_id:
            raise ValueError("Could not determine snapshot ID from associated-directories archive metadata.")
        self.execute(
            tasks,
            snapshot_id=snapshot_id,
            archive_path=archive_path,
            before_publish=before_publish,
        )

    @coordinated("path_catalogue")
    def execute(
        self,
        tasks: list[AssociationRestoreTask],
        *,
        snapshot_id: str,
        archive_path: Path | None = None,
        before_publish: Callable[[], None] | None = None,
    ) -> None:
        """Persist recovery paths, stage every copy, publish, then finalize.

        Args:
            tasks (list[AssociationRestoreTask]): Complete AD restore plan with distinct extracted source, sibling
                staging, target and backup paths.
            snapshot_id (str): Snapshot identity embedded in the validated associated-directories archive.
            archive_path (Path | None): Input ZIP to keep outside the restored directories.
            before_publish (Callable[[], None] | None): Optional verification callback before changing destinations.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.

        Notes:
            Every owned path is journaled before copying. All copies finish before the first destination swap. Failure
            follows the existing rollback decision, while final cleanup runs only after committed state.
        """
        if not isinstance(snapshot_id, str) or not snapshot_id:
            raise ValueError("An associated-directories restore requires a snapshot ID.")
        scope = local_restore_scope(self.path_catalogue, self.settings)
        context = (self.path_catalogue, self.settings) if scope is not None else None
        if scope is not None:
            scope.mkdir(parents=True, exist_ok=True)
            SnapshotRecoveryService.recover_pending_transactions(scope, client_context=context)
        journal = SnapshotTransactionJournal.begin(
            scope or self.path_catalogue,
            "restore_associations_manifest",
            {"entries": [], "snapshot_id": snapshot_id},
            client_id=client_identity(self.path_catalogue, self.settings),
            catalogue=self.path_catalogue,
        )

        # Journal all owned paths before creating the first staging copy.
        try:
            entries: list[ReplacementEntry] = [
                {
                    "folder_id": task.folder_id,
                    "stage": task.staged_dir.as_posix(),
                    "destination": task.destination.as_posix(),
                    "backup": task.backup_dest.as_posix(),
                    "had_original": task.had_original,
                }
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
            if before_publish is not None:
                before_publish()
            prefixes = self.settings.local_source_excluded_directory_prefixes
            for task in tasks:
                require_no_excluded_source_directories(task.destination, prefixes)
            publish_replacements(journal)
            for task in tasks:
                if task.had_original:
                    require_no_excluded_source_directories(task.backup_dest, prefixes)

            # Preserve the two existing durable decisions before cleanup.
            journal.set_state("commit_decided")
            journal.set_state("committed")
        except Exception as e:
            logger.exception("Failed to restore associated directories archive=%s journal=%s; rolling back", archive_path or "-", journal.path)
            try:
                journal.decide_rollback(client_context=context)
            except Exception as rollback_error:
                logger.exception("Associated-directory restore rollback is incomplete; journal retained at '%s'.", journal.path)
                e.add_note(f"Persistent recovery journal retained at '{journal.path}': {rollback_error}")
            raise IOError(f"Failed to restore associated directories: {e}") from e

        RetainedOriginalRegistry.for_catalogue(self.path_catalogue, self.settings).register_transaction(
            snapshot_id,
            journal.workspace.name,
            "restore_associations_manifest",
            entries,
        )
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
            validate_staged_restore_paths(task.extracted_dir, task.staged_dir)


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
    def restore(self, temp_dir_path: Path, metadata: _ArchiveMetadata, *, archive_path: Path | None = None, before_publish: Callable[[], None] | None = None) -> None:
        """Replace a complete snapshot root after checking its embedded identity and associations.

        Args:
            temp_dir_path (Path): Extraction root owned by the surrounding temporary-directory context.
            metadata (_ArchiveMetadata): Validated archive interpretation or staged JSON names used by this operation.
            archive_path (Path | None): Input ZIP to keep outside the replaced snapshot tree.
            before_publish (Callable[[], None] | None): Optional verification callback before changing destinations.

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
            validate_staged_restore_paths(temp_dir_path, staged_path)
            actual = validate_staged_snapshot_tree(staged_path, restored_snapshot.id, self.settings.json_filename)
            if association_identities(actual.directories) != association_identities(restored_snapshot.directories):
                raise ValueError("Staged snapshot associations changed while copying the backup.")
            validate_backup_separation([destination], self.settings.backup_path, archive_path=archive_path)
            if before_publish is not None:
                before_publish()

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
            logger.exception("Failed to restore snapshot directory archive=%s", archive_path or "-")
            raise IOError(f"Failed to restore snapshot directory: {e}") from e
