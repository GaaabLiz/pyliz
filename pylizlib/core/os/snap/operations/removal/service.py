"""Back up and transactionally remove confirmed live snapshot associations."""

import stat
from collections.abc import Collection
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.callbacks import MessageCallback
from pylizlib.core.os.snap.domain import SnapDirAssociation
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase, report_progress
from pylizlib.core.os.snap.operations.backup.service import SnapshotArchiveService
from pylizlib.core.os.snap.operations.removal.installed import InstalledCopyRemover
from pylizlib.core.os.snap.storage.archives.contents import verify_displaced_sources
from pylizlib.core.os.snap.storage.client_paths import mapped_paths_for
from pylizlib.core.os.snap.storage.client_state import client_identity, local_transaction_scope
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.destinations import validate_destructive_destinations
from pylizlib.core.os.snap.storage.journal.removal import removal_displacement
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal, recover_storage_transactions, rename_and_sync


class SnapshotRemovalService:
    """Remove live snapshot data using the selected source of destinations.

    Attributes:
        storage (SnapshotStorage): Live snapshot, catalogue paths and backup settings.
        installed_copies (InstalledCopyRemover): Removal based on the installation registry.
    """

    def __init__(self, storage: SnapshotStorage):
        """Bind the snapshot for local or registered removal.

        Args:
            storage (SnapshotStorage): Snapshot, catalogue and backup settings.

        Returns:
            None: The service retains the storage and its removal collaborator.
        """
        self.storage = storage
        self.installed_copies = InstalledCopyRemover(storage)

    def existing_associations(self) -> list[tuple[SnapDirAssociation, Path]]:
        """Select live directories and validate their paths before confirmation or removal.

        Returns:
            list[tuple[SnapDirAssociation, Path]]: Associations paired with present local directories.

        Raises:
            NotADirectoryError: An associated entry exists and is not a directory.
            ValueError: A selected directory is unsafe for removal.
        """
        targets = []
        storage = self.storage
        paths = mapped_paths_for(storage)
        for association in storage.snapshot.directories:
            path = Path(association.original_path).absolute() if paths is None else paths[association.folder_id]
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISDIR(mode):
                raise NotADirectoryError(f"The associated path '{path}' must point to a local folder.")
            targets.append((association, path))

        if targets:
            validate_destructive_destinations(
                ((association.folder_id, path) for association, path in targets),
                catalogue_path=storage.path_catalogue,
                origin_os=storage.snapshot.os_created if paths is None else None,
                operation="delete associated folders",
                backup_path=storage.settings.backup_path,
            )
        return targets

    def remove_confirmed_associations(
        self,
        expected_paths: Collection[Path],
        *,
        verify_backup: bool = False,
        message_callback: MessageCallback | None = None,
    ) -> Path | None:
        """Archive and remove the exact confirmed association paths under the catalogue lock.

        Args:
            expected_paths (Collection[Path]): Exact local paths shown for confirmation.
            verify_backup (bool): Compare the displaced trees with the ZIP before committing.
            message_callback (MessageCallback | None): Optional callback for backup progress messages.

        Returns:
            Path | None: Published archive, or None when no directories were confirmed or remain.

        Raises:
            SourceChangedError: Verification found a discrepancy and the displaced directories were restored.
            ValueError: Confirmed paths changed, backup storage is unset, or a destination is unsafe.
        """
        logger.info(
            "Removing confirmed snapshot associations snapshot=%s confirmed_paths=%s verify_backup=%s",
            self.storage.snapshot.id,
            len(expected_paths),
            verify_backup,
        )
        report_phase(SnapshotOperationPhase.VALIDATING)
        storage = self.storage
        recover_storage_transactions(storage)
        targets = self.existing_associations()
        if {path for _, path in targets} != set(expected_paths):
            logger.warning("Confirmed association paths changed snapshot=%s confirmed=%s current=%s", storage.snapshot.id, len(expected_paths), len(targets))
            raise ValueError("The associated folders changed. Review the list and try again.")
        if not targets:
            logger.info("No associated directories to remove snapshot=%s", storage.snapshot.id)
            return None

        backup_path = storage.settings.backup_path
        if backup_path is None:
            raise ValueError("Set a backup folder before deleting associated folders.")
        archive = SnapshotArchiveService(storage).create_backup_for_associations(
            backup_path,
            "beforeRemove",
            [
                association if Path(association.original_path) == path else SnapDirAssociation(index=association.index, folder_id=association.folder_id, original_path=path.as_posix())
                for association, path in targets
            ],
            message_callback,
        )
        logger.info("Published association-removal backup snapshot=%s archive=%s paths=%s", storage.snapshot.id, archive, len(targets))

        entries = [{"folder_id": association.folder_id, "destination": str(path)} for association, path in targets]
        local_scope = local_transaction_scope(storage.path_catalogue, storage.settings, storage.snapshot.id)
        if local_scope is not None:
            local_scope.mkdir(parents=True, exist_ok=True)
        journal = SnapshotTransactionJournal.begin(
            local_scope or storage.path_snapshot,
            "remove_associations",
            {"entries": entries, "retain_displaced": verify_backup, "local_removal": local_scope is not None},
            client_id=client_identity(storage.path_catalogue, storage.settings),
            catalogue=storage.path_catalogue,
        )
        try:
            report_phase(SnapshotOperationPhase.PUBLISHING)
            displaced = self._move_associations_to_holding_paths(journal, targets)

            if verify_backup:
                report_phase(SnapshotOperationPhase.VERIFYING)
                verify_displaced_sources(archive, displaced, subject="Associated folder")
        except Exception:
            logger.exception("Association removal failed snapshot=%s journal=%s; rolling back", storage.snapshot.id, journal.path)
            journal.decide_rollback(storage)
            raise

        report_phase(SnapshotOperationPhase.FINALIZING)
        journal.set_state("commit_decided")
        journal.recover(storage)
        logger.info("Removed confirmed snapshot associations snapshot=%s archive=%s paths=%s", storage.snapshot.id, archive, len(targets))
        return archive

    @staticmethod
    def _move_associations_to_holding_paths(journal: SnapshotTransactionJournal, targets: list[tuple[SnapDirAssociation, Path]]) -> dict[str, Path]:
        """Move each selected directory beside its original path before commit.

        Args:
            journal (SnapshotTransactionJournal): Journal that owns the temporary paths.
            targets (list[tuple[SnapDirAssociation, Path]]): Validated associations in journal entry order.

        Returns:
            dict[str, Path]: Backup member names paired with the directories moved aside.

        Raises:
            NotADirectoryError: A selected path no longer names a directory.
            FileExistsError: A generated holding path is already occupied.
            OSError: A validated directory could not be moved.
        """
        displaced = {}
        for index, (association, path) in enumerate(targets):
            holding_path = removal_displacement(journal, path, index)
            assert_no_link_components(path)
            if not stat.S_ISDIR(path.lstat().st_mode):
                raise NotADirectoryError(path)
            if holding_path.exists(follow_symlinks=False):
                raise FileExistsError(holding_path)
            rename_and_sync(path, holding_path)
            displaced[association.directory_name] = holding_path
            report_progress(100 * (index + 1) // len(targets))
        return displaced
