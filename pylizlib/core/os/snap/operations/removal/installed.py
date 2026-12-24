"""Back up and remove copies tracked by the installation registry."""

import hashlib
import stat
from collections.abc import Collection
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.directories import remove_directory_or_move_to_temp
from pylizlib.core.os.filesystem.tree import is_link_or_junction
from pylizlib.core.os.snap.callbacks import MessageCallback
from pylizlib.core.os.snap.domain import SnapDirAssociation
from pylizlib.core.os.snap.operations.backup.service import SnapshotArchiveService
from pylizlib.core.os.snap.storage.archives.contents import verify_displaced_sources
from pylizlib.core.os.snap.storage.client_state import client_state_root
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.destinations import validate_backup_separation, validate_destructive_destinations
from pylizlib.core.os.snap.storage.install_registry import InstalledCopy, InstalledCopyRegistry
from pylizlib.core.os.snap.storage.transactions import recover_storage_transactions


class InstalledCopyRemover:
    """Remove local copies according to their persisted installation records.

    Attributes:
        storage (SnapshotStorage): Snapshot, catalogue and backup settings for the removal.
    """

    def __init__(self, storage: SnapshotStorage):
        """Bind the snapshot whose registered copies may be removed.

        Args:
            storage (SnapshotStorage): Snapshot and its validated storage paths.

        Returns:
            None: The remover retains the storage context.
        """
        self.storage = storage

    @coordinated("storage.path_catalogue")
    def get_removable_paths(self) -> list[Path] | None:
        """Return registered, present real directories; None means legacy state is unknown.

        Returns:
            list[Path] | None: Present registered directories, an empty list when none are present, or None when
                installation history is unknown.

        Raises:
            RuntimeError: A previous removal is pending review.
            ValueError: A registered target is unsafe for removal.
        """
        logger.debug("Planning installed-copy removal snapshot=%s", self.storage.snapshot.id)
        recover_storage_transactions(self.storage)
        registry = InstalledCopyRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings)
        targets = self._registered_targets(registry)
        if targets is None:
            logger.warning("Installed-copy history is unknown snapshot=%s", self.storage.snapshot.id)
            return None
        if targets:
            self._validate_targets(targets)
        paths = [record.path for record in targets]
        logger.debug("Planned installed-copy removal snapshot=%s paths=%s", self.storage.snapshot.id, len(paths))
        return paths

    @coordinated("storage.path_catalogue")
    def remove_installed_copies(
        self,
        message_callback=None,
        *,
        expected_paths: Collection[Path] | None = None,
        verify_backup: bool = False,
    ) -> Path | None:
        """Back up and remove only destinations recorded by a completed installation.

        Args:
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            expected_paths (Collection[Path] | None): Exact confirmed destinations to check under the removal lock.
            verify_backup (bool): Compare the published archive with each live destination before removal.

        Returns:
            Path | None: Published backup path, or None when there are no registered local copies to remove.

        Raises:
            RuntimeError: Legacy installation history is unknown or a previous removal needs review.
            ExceptionGroup: One or more directories or registration updates failed; successful removals remain
                unregistered while failed targets remain recorded.
            NotADirectoryError: A registered destination is no longer a real directory.
            SnapshotIncompleteError: A selected directory cannot be completely backed up; nothing is removed.
            ValueError: Backup storage is not configured, a target is unsafe, or the confirmed path set differs.
            SourceChangedError: A live directory differs from its published backup; no directory is removed.
        """
        logger.info("Removing registered installed copies snapshot=%s", self.storage.snapshot.id)
        recover_storage_transactions(self.storage)
        registry = InstalledCopyRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings)
        targets = self._registered_targets(registry)
        if targets is None:
            logger.error("Cannot remove installed copies: installation history is unknown snapshot=%s", self.storage.snapshot.id)
            raise RuntimeError("Installed destinations are unknown for this legacy snapshot. Install it once with this version before automatic removal.")
        if expected_paths is not None and {record.path for record in targets} != set(expected_paths):
            logger.warning("Confirmed installed-copy paths changed snapshot=%s confirmed=%s current=%s", self.storage.snapshot.id, len(expected_paths), len(targets))
            raise ValueError("The installed folders changed. Review the list and try again.")
        if not targets:
            registry.set(self.storage.snapshot.id, [])
            logger.info("No registered installed copies to remove snapshot=%s", self.storage.snapshot.id)
            return None

        self._validate_targets(targets)
        backup_path = self.storage.settings.backup_path
        if backup_path is None:
            raise ValueError("Cannot remove installed copies without a configured backup_path.")

        backup_associations = self._backup_associations(targets)
        backup = SnapshotArchiveService(self.storage).create_backup_for_associations(backup_path, "beforeRemove", backup_associations, message_callback)
        logger.info("Published installed-copy removal backup snapshot=%s archive=%s targets=%s", self.storage.snapshot.id, backup, len(targets))
        if verify_backup:
            verify_displaced_sources(
                backup,
                {association.directory_name: Path(association.original_path) for association in backup_associations},
                subject="Installed folder",
            )
        self._remove_targets(registry, targets, message_callback)
        logger.info("Removed registered installed copies snapshot=%s targets=%s", self.storage.snapshot.id, len(targets))
        return backup

    def _remove_targets(self, registry: InstalledCopyRegistry, targets: list[InstalledCopy], message_callback: MessageCallback | None) -> None:
        """Remove backed-up copies and persist the outcome of each attempt.

        Args:
            registry (InstalledCopyRegistry): Registry tracking the surviving and pending copies.
            targets (list[InstalledCopy]): Present copies included in the published backup.
            message_callback (MessageCallback | None): Status observer for directory removal.

        Returns:
            None: All selected copies were removed and unregistered.

        Raises:
            ExceptionGroup: One or more removals or their registry updates failed.
        """

        # Prune destinations that were already absent only after the full backup succeeds.
        remaining = list(targets)
        registry.set(self.storage.snapshot.id, remaining)
        failures: list[Exception] = []
        for record in targets:
            path = record.path
            pending = _records_with_state(remaining, record, "removing")
            try:
                registry.set(self.storage.snapshot.id, pending)
            except Exception as error:
                logger.exception("Could not mark installed copy pending removal snapshot=%s path=%s", self.storage.snapshot.id, path)
                error.add_note(f"Could not mark '{path}' as pending removal; no directory was removed.")
                failures.append(error)
                break
            remaining = pending

            try:
                logger.info("Removing registered installed copy at '%s'", path)
                remove_directory_or_move_to_temp(path, message_callback=message_callback)
            except Exception as error:
                reconciled = self._reconcile_failed_removal(registry, remaining, record, error)
                failures.append(error)
                if reconciled is None:
                    break
                remaining = reconciled
                continue

            remaining = _records_without_copy(remaining, record)
            try:
                registry.set(self.storage.snapshot.id, remaining)
            except Exception as error:
                logger.exception("Removed directory but could not update installation registry snapshot=%s path=%s", self.storage.snapshot.id, path)
                error.add_note(f"The directory was removed, but its installation record could not be updated: {path}")
                failures.append(error)
                break

        if failures:
            logger.error(
                "Installed-copy removal incomplete snapshot=%s failures=%s pending_paths=%s",
                self.storage.snapshot.id,
                [str(error) for error in failures],
                [str(record.path) for record in remaining],
            )
            raise ExceptionGroup("Failed to remove one or more installed copies.", failures)

    def _reconcile_failed_removal(
        self,
        registry: InstalledCopyRegistry,
        remaining: list[InstalledCopy],
        record: InstalledCopy,
        error: Exception,
    ) -> list[InstalledCopy] | None:
        """Reconcile a pending record with the copy's state after a removal error.

        Args:
            registry (InstalledCopyRegistry): Registry owning the pending record.
            remaining (list[InstalledCopy]): Records including the pending copy.
            record (InstalledCopy): Copy whose removal raised an error.
            error (Exception): Removal failure to annotate with the resulting state.

        Returns:
            list[InstalledCopy] | None: Updated records after reconciliation, or None when review is needed before
                removing further copies.
        """
        path = record.path
        try:
            path.lstat()
            path_was_removed = False
        except FileNotFoundError:
            path_was_removed = True
        except OSError as inspect_error:
            error.add_note(f"Could not inspect '{path}' after the removal error; its record remains pending: {inspect_error}")
            return None

        if path_was_removed:
            updated = _records_without_copy(remaining, record)
            try:
                registry.set(self.storage.snapshot.id, updated)
            except Exception as registry_error:
                error.add_note(f"The directory is absent, but its installation record could not be updated: {registry_error}")
                return None
            error.add_note(f"The directory is absent and was unregistered: {path}")
            return updated

        restored = _records_with_state(remaining, record, "installed")
        try:
            registry.set(self.storage.snapshot.id, restored)
        except Exception as restore_error:
            error.add_note(f"Removal state remains pending for '{path}': {restore_error}")
            return None
        logger.exception("Failed to remove installed directory '%s': %s", path, error)
        error.add_note(f"Installed copy: {path}")
        return restored

    def _registered_targets(self, registry: InstalledCopyRegistry) -> list[InstalledCopy] | None:
        """Read uniquely owned, present directories from the installation registry.

        Args:
            registry (InstalledCopyRegistry): Local registry for the selected catalogue.

        Returns:
            list[InstalledCopy] | None: Present directories in registry order, or None for an untracked snapshot.

        Raises:
            RuntimeError: A recorded destination is still pending removal.
            NotADirectoryError: A present registered destination is not a real directory.
        """
        records = registry.get(self.storage.snapshot.id, require_unique=True)
        if records is None:
            return None
        if any(record.state == "removing" for record in records):
            logger.error("A previous installed-copy removal is still pending snapshot=%s", self.storage.snapshot.id)
            raise RuntimeError("A previous removal was interrupted; review the local backup before retrying.")

        targets = []
        for record in records:
            if record.state != "installed":
                continue
            path = record.path
            try:
                mode = path.lstat().st_mode
            except FileNotFoundError:
                continue
            if is_link_or_junction(path) or not stat.S_ISDIR(mode):
                raise NotADirectoryError(f"Registered install destination '{path}' is not a real directory.")
            targets.append(record)
        return targets

    def _validate_targets(self, targets: list[InstalledCopy]) -> None:
        """Check that the registered directories can be selected for removal.

        Args:
            targets (list[InstalledCopy]): Present registered directories.

        Returns:
            None: Every target passes the removal path checks.
        """
        validate_backup_separation((record.path for record in targets), client_state_root(self.storage.path_catalogue, self.storage.settings))
        validate_destructive_destinations(
            [(record.folder_id, record.path) for record in targets],
            catalogue_path=self.storage.path_catalogue,
            origin_os=self.storage.snapshot.os_created if self.storage.settings.client_state_directory is None else None,
            operation="remove installed copies",
            backup_path=self.storage.settings.backup_path,
        )

    @staticmethod
    def _backup_associations(targets: list[InstalledCopy]) -> list[SnapDirAssociation]:
        """Build an archive-only association list for the recorded local destinations.

        Args:
            targets (list[InstalledCopy]): Registered destinations selected for backup.

        Returns:
            list[SnapDirAssociation]: Archive associations using unique IDs and the selected absolute paths.
        """
        associations = []
        used_ids = set()
        for index, record in enumerate(targets):
            path = record.path
            folder_id = record.folder_id
            if folder_id in used_ids:
                folder_id = f"{folder_id}_{hashlib.sha256(path.as_posix().encode('utf-8')).hexdigest()[:12]}"
            while folder_id in used_ids:
                folder_id += "_copy"
            used_ids.add(folder_id)
            associations.append(SnapDirAssociation(index=index, original_path=path.as_posix(), folder_id=folder_id))
        return associations


def _records_with_state(records: list[InstalledCopy], target: InstalledCopy, state: str) -> list[InstalledCopy]:
    """Copy the records with the selected destination in a new state.

    Args:
        records (list[InstalledCopy]): Current list of records in registry order.
        target (InstalledCopy): Destination matched by association ID and path.
        state (str): Registry state to assign to the selected destination.

    Returns:
        list[InstalledCopy]: Updated records in their original order.
    """
    identity = (target.folder_id, target.path)
    return [InstalledCopy(record.folder_id, record.path, state, record.installation_id) if (record.folder_id, record.path) == identity else record for record in records]


def _records_without_copy(records: list[InstalledCopy], target: InstalledCopy) -> list[InstalledCopy]:
    """Drop one destination identified by its association ID and path.

    Args:
        records (list[InstalledCopy]): Current list of records in registry order.
        target (InstalledCopy): Copy to exclude from the returned list.

    Returns:
        list[InstalledCopy]: Remaining records in their original order.
    """
    identity = (target.folder_id, target.path)
    return [record for record in records if (record.folder_id, record.path) != identity]
