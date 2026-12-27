"""Lifecycle operations on complete stored snapshot trees."""

from datetime import datetime, timezone
from pathlib import Path

from pylizlib.core.data.gen import gen_random_string
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.directories import remove_directory_or_move_to_temp
from pylizlib.core.os.filesystem.tree import exclude_source_directories
from pylizlib.core.os.snap.callbacks import MessageCallback, report_directory_progress
from pylizlib.core.os.snap.domain import BackupType, validate_directory_component
from pylizlib.core.os.snap.models.state import CapturedContentState
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_detail, report_phase, report_progress, with_operation_feedback
from pylizlib.core.os.snap.operations.backup.service import SnapshotArchiveService
from pylizlib.core.os.snap.storage.client_paths import ClientPaths
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import catalogue_access, coordinated, observer_callback
from pylizlib.core.os.snap.storage.destinations import validate_associations_outside_backups
from pylizlib.core.os.snap.storage.install_registry import InstalledCopyRegistry
from pylizlib.core.os.snap.storage.publication import publish_snapshot_tree, publish_staged_snapshot_tree, validate_staged_snapshot_tree
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal, recover_storage_transactions
from pylizlib.core.os.snap.storage.tree import assert_destination_outside_source


class SnapshotLifecycle:
    """Create, delete and duplicate snapshot roots using existing publication rules.

    Attributes:
        storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
            for this operation.
    """

    def __init__(self, storage: SnapshotStorage):
        """Bind the live model and its originally captured snapshot destinations.

        Args:
            storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
                for this operation.

        Returns:
            None: No return value.
        """
        self.storage = storage

    def create(self, progress_callback=None, message_callback=None, *, replace_existing: bool = False):
        """Creates the snapshot by preparing its contents and metadata in staging.

        Existing IDs are rejected unless replace_existing=True. An explicit
        replacement retains the old directory until publication succeeds and
        restores it if publication fails. Cleanup runs after commit.

        Args:
            progress_callback (SnapshotPercentCallback | None): Optional observer receiving integer aggregate
                percentage from 0 through 100; return values do not cancel the operation.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            replace_existing (bool): Allow an existing snapshot ID to be replaced when True; otherwise collisions are
                rejected.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            FileExistsError: If the destination exists and replacement is disabled.

        Notes:
            Progress is equal-directory-weight integer percentage; an empty snapshot reports 100 once. With no
            observer, no preliminary byte-total scan is introduced. Captured times use aware UTC; name/date_created
            defaults remain unchanged.
        """
        logger.debug(
            "Validating snapshot creation id=%s catalogue=%s destination=%s",
            self.storage.snapshot.id,
            self.storage.path_catalogue,
            self.storage.path_snapshot,
        )
        try:
            self.storage.snapshot.validate()
            validate_directory_component(self.storage.settings.json_filename, "Snapshot JSON filename")
            self.storage.root_path()
            for association in self.storage.snapshot.directories:
                assert_destination_outside_source(association.original_path, self.storage.path_catalogue)
        except Exception:
            logger.exception("Snapshot creation preflight failed id=%s catalogue=%s", self.storage.snapshot.id, self.storage.path_catalogue)
            raise
        with catalogue_access(self.storage.path_catalogue):
            validate_associations_outside_backups(self.storage.snapshot, self.storage.settings.backup_path)
            progress_callback = with_operation_feedback(observer_callback(progress_callback), report_progress)
            message_callback = with_operation_feedback(observer_callback(message_callback), report_detail)
            recover_storage_transactions(self.storage)
            if not replace_existing and (self.storage.path_snapshot.exists() or self.storage.path_snapshot.is_symlink()):
                raise FileExistsError(f"Snapshot destination '{self.storage.path_snapshot}' already exists.")

            had_original = self.storage.path_snapshot.exists() or self.storage.path_snapshot.is_symlink()
            install_registry = InstalledCopyRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings)
            if not had_original:
                install_registry.set(self.storage.snapshot.id, [])
            journal = SnapshotTransactionJournal.begin(
                self.storage.path_catalogue,
                "snapshot_tree",
                {"snapshot_id": self.storage.snapshot.id, "had_original": had_original},
            )
            transaction_path = journal.workspace
            staging_path = transaction_path / "snapshot"
            backup_path = transaction_path / "original"
            previous_state = CapturedContentState.capture(self.storage.snapshot)
            logger.info("Creating snapshot id=%s associations=%s", self.storage.snapshot.id, len(self.storage.snapshot.directories))
            try:
                report_phase(SnapshotOperationPhase.COPYING)
                self._stage_snapshot_contents(staging_path, progress_callback, message_callback)
                if not had_original and self.storage.settings.client_state_directory is not None:
                    ClientPaths(self.storage).write(
                        {directory.folder_id: Path(directory.original_path) for directory in self.storage.snapshot.directories},
                        staging_root=staging_path,
                    )
                publish_staged_snapshot_tree(journal, self.storage.path_snapshot, replace_existing=replace_existing, operation="creation")
            except Exception as error:
                logger.exception("Snapshot creation failed id=%s journal=%s; restoring in-memory capture state", self.storage.snapshot.id, journal.path)
                previous_state.restore_associations(self.storage.snapshot)
                previous_state.restore_capture_interval(self.storage.snapshot)
                try:
                    journal.decide_rollback()
                except Exception as rollback_error:
                    logger.exception("Snapshot creation rollback is incomplete; journal retained at '%s'.", journal.path)
                    error.add_note(f"Persistent recovery journal retained at '{journal.path}': {rollback_error}")
                raise

            journal.finalize([backup_path], "Snapshot creation")
            logger.info("Created snapshot id=%s", self.storage.snapshot.id)

    @coordinated("storage.path_catalogue")
    def delete(self, message_callback: MessageCallback | None = None, *, backup_path: Path | None = None) -> Path | None:
        """Delete the stored tree after publishing any requested backup.

        Backup failures abort the delete. Clearing the installed-copy record
        after a successful delete is best effort.

        Args:
            message_callback (MessageCallback | None): Observer for the removal of the stored tree.
            backup_path (Path | None): Directory for the pre-delete archive, or None to skip the backup.

        Returns:
            Path | None: Published archive path if a backup was requested, otherwise None.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        logger.info(
            "Deleting snapshot id=%s catalogue=%s backup_requested=%s",
            self.storage.snapshot.id,
            self.storage.path_catalogue,
            backup_path is not None,
        )
        backup = None
        if backup_path is not None:
            backup = SnapshotArchiveService(self.storage).create_backup(backup_path, "beforeDelete", BackupType.SNAPSHOT_DIRECTORY)

        recover_storage_transactions(self.storage)
        report_phase(SnapshotOperationPhase.PUBLISHING)
        remove_directory_or_move_to_temp(self.storage.root_path(), message_callback=message_callback)
        try:
            InstalledCopyRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings).set(self.storage.snapshot.id, [])
        except Exception as error:
            logger.warning("Could not clear installed-copy history for deleted snapshot '%s': %s", self.storage.snapshot.id, error)
        logger.info("Deleted snapshot id=%s backup=%s", self.storage.snapshot.id, backup or "-")
        return backup

    @coordinated("storage.path_catalogue")
    def duplicate(self, message_callback: MessageCallback | None = None) -> None:
        """Copy the captured tree and publish it with its own metadata and identity.

        The duplicate keeps the original capture interval and starts with an
        empty installation record.

        Args:
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            FileNotFoundError: If the original snapshot path does not exist.
        """
        logger.info("Duplicating snapshot id=%s catalogue=%s", self.storage.snapshot.id, self.storage.path_catalogue)
        recover_storage_transactions(self.storage)
        source_path = self.storage.root_path()
        if not source_path.exists():
            raise FileNotFoundError(f"The snapshot path {source_path} does not exist.")

        duplicate = self.storage.snapshot.clone()
        validate_associations_outside_backups(duplicate, self.storage.settings.backup_path)
        duplicate.id = gen_random_string(self.storage.settings.snap_id_length)
        duplicate.name = self.storage.snapshot.name + " Copy"
        duplicate.date_created = datetime.now()
        duplicate_path = self.storage.path_catalogue / duplicate.folder_name
        if not (duplicate_path.exists() or duplicate_path.is_symlink()):
            InstalledCopyRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings).set(duplicate.id, [])

        def prepare_duplicate(staging_path: Path) -> None:
            """Write and validate cloned metadata before making the duplicate visible.

            Args:
                staging_path (Path): Private tree receiving a complete copy before any final name is published.

            Returns:
                None: No return value.
            """
            json_path = staging_path / validate_directory_component(self.storage.settings.json_filename, "Snapshot JSON filename")
            self.storage.metadata.to_json(duplicate, json_path)
            validate_staged_snapshot_tree(
                staging_path,
                duplicate.id,
                self.storage.settings.json_filename,
                metadata_reader=self.storage.metadata.from_json,
            )

        publish_snapshot_tree(
            self.storage.root_path(),
            duplicate.folder_name,
            self.storage.path_catalogue,
            prepare_staging=prepare_duplicate,
            copy_strategy=self.storage.settings.copy_strategy,
            message_callback=message_callback,
            operation="Snapshot duplication",
            omit_client_paths=True,
        )
        logger.info("Duplicated snapshot source_id=%s new_id=%s path=%s", self.storage.snapshot.id, duplicate.id, duplicate_path)

    def _stage_associations(self, staging_path: Path, progress_callback, message_callback) -> None:
        """Capture every association and its manifest before writing staged metadata.

        Supply a byte-progress adapter only when the caller requested progress,
        so a create without an observer does not perform a preliminary byte scan.

        Args:
            staging_path (Path): Private tree receiving a complete copy before any final name is published.
            progress_callback (SnapshotPercentCallback | None): Optional observer receiving integer aggregate
                percentage from 0 through 100; return values do not cancel the operation.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.
        """

        # We need to distribute the progress among directories if there are multiple.
        total_dirs = len(self.storage.snapshot.directories)
        retained = RetainedOriginalRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings)
        for i, snap_dir in enumerate(self.storage.snapshot.directories):
            logger.debug(
                "Capturing snapshot association id=%s folder_id=%s source=%s destination=%s strategy=%s",
                self.storage.snapshot.id,
                snap_dir.folder_id,
                snap_dir.original_path,
                staging_path / snap_dir.directory_name,
                type(self.storage.settings.copy_strategy).__name__,
            )

            def dir_progress(copied, total):
                """Adapt copy byte counts to the current directory position.

                Args:
                    copied (int): Bytes copied for the current directory, passed to the aggregate percentage adapter.
                    total (int): Estimated total bytes for the current directory; zero-byte directories still complete.

                Returns:
                    None: No return value.
                """
                report_directory_progress(progress_callback, i, total_dirs, copied, total)

            manifest = {}
            source_root = Path(snap_dir.original_path)
            with exclude_source_directories(
                (source_root,),
                self.storage.settings.local_source_excluded_directory_prefixes,
                exact_paths=retained.paths_below((source_root,)),
            ):
                snap_dir.copy_install_to(
                    staging_path,
                    progress_callback=dir_progress if progress_callback else None,
                    message_callback=message_callback,
                    copy_strategy=self.storage.settings.copy_strategy,
                    manifest=manifest,
                )

    def _stage_snapshot_contents(self, staging_path: Path, progress_callback, message_callback) -> None:
        """Acquire every source and persist captured metadata before publishing names.

        Args:
            staging_path (Path): Private tree receiving a complete copy before any final name is published.
            progress_callback (SnapshotPercentCallback | None): Optional observer receiving integer aggregate
                percentage from 0 through 100; return values do not cancel the operation.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.
        """
        self.storage.snapshot.capture_started_at = datetime.now(timezone.utc)
        self.storage.snapshot.capture_completed_at = None
        staging_path.mkdir()

        self._stage_associations(staging_path, progress_callback, message_callback)
        self.storage.snapshot.capture_completed_at = datetime.now(timezone.utc)
        if progress_callback and not self.storage.snapshot.directories:
            progress_callback(100)

        # Write json to staging BEFORE making it the final destination
        json_path = staging_path / validate_directory_component(self.storage.settings.json_filename, "Snapshot JSON filename")
        self.storage.metadata.to_json(self.storage.snapshot, json_path)
