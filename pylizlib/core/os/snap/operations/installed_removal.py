"""Back up and remove copies tracked by the installation registry."""

import hashlib
import stat
from collections.abc import Collection
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.directories import remove_directory_or_move_to_temp
from pylizlib.core.os.filesystem.tree import is_link_or_junction
from pylizlib.core.os.snap.domain import SnapDirAssociation
from pylizlib.core.os.snap.operations.archives import SnapshotArchiveService
from pylizlib.core.os.snap.operations.destinations import validate_destructive_destinations
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import coordinated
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
        recover_storage_transactions(self.storage)
        records = InstalledCopyRegistry(self.storage.path_catalogue).get(self.storage.snapshot.id, require_unique=True)
        if records is None:
            return None
        if any(record.state == "removing" for record in records):
            raise RuntimeError("A previous removal was interrupted; review the local backup before retrying.")
        targets = self._existing_registered_targets(records, reject_invalid=True)
        if targets:
            validate_destructive_destinations(
                [(record.folder_id, path) for record, path in targets],
                catalogue_path=self.storage.path_catalogue,
                origin_os=self.storage.snapshot.os_created,
                operation="remove installed copies",
                backup_path=self.storage.settings.backup_path,
            )
        return [path for _, path in targets]

    @coordinated("storage.path_catalogue")
    def remove_installed_copies(self, message_callback=None, *, expected_paths: Collection[Path] | None = None) -> Path | None:
        """Back up and remove only destinations recorded by a completed installation.

        Args:
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            expected_paths (Collection[Path] | None): Exact confirmed destinations to check under the removal lock.

        Returns:
            Path | None: Published backup path, or None when there are no registered local copies to remove.

        Raises:
            RuntimeError: Legacy installation history is unknown or a previous removal needs review.
            ExceptionGroup: One or more directories or registration updates failed; successful removals remain
                unregistered while failed targets remain recorded.
            NotADirectoryError: A registered destination is no longer a real directory.
            SnapshotIncompleteError: A selected directory cannot be completely backed up; nothing is removed.
            ValueError: Backup storage is not configured, a target is unsafe, or the confirmed path set differs.
        """
        recover_storage_transactions(self.storage)
        registry = InstalledCopyRegistry(self.storage.path_catalogue)
        records = registry.get(self.storage.snapshot.id, require_unique=True)
        if records is None:
            raise RuntimeError("Installed destinations are unknown for this legacy snapshot. Install it once with this version before automatic removal.")
        if any(record.state == "removing" for record in records):
            raise RuntimeError("A previous removal was interrupted; review the local backup before retrying.")

        targets = self._existing_registered_targets(records, reject_invalid=True)
        if expected_paths is not None and {path for _, path in targets} != set(expected_paths):
            raise ValueError("The installed folders changed. Review the list and try again.")
        if not targets:
            registry.set(self.storage.snapshot.id, [])
            return None

        validate_destructive_destinations(
            [(record.folder_id, path) for record, path in targets],
            catalogue_path=self.storage.path_catalogue,
            origin_os=self.storage.snapshot.os_created,
            operation="remove installed copies",
            backup_path=self.storage.settings.backup_path,
        )
        backup_path = self.storage.settings.backup_path
        if backup_path is None:
            raise ValueError("Cannot remove installed copies without a configured backup_path.")

        backup_associations = self._backup_associations(targets)
        backup = SnapshotArchiveService(self.storage).create_backup_for_associations(backup_path, "beforeRemove", backup_associations, message_callback)

        # Prune destinations that were already absent only after the full backup succeeds.
        remaining = [record for record, _ in targets]
        registry.set(self.storage.snapshot.id, remaining)
        failures = []
        for record, path in targets:
            pending = [InstalledCopy(current.folder_id, current.path, "removing") if (current.folder_id, current.path) == (record.folder_id, record.path) else current for current in remaining]
            try:
                registry.set(self.storage.snapshot.id, pending)
            except Exception as error:
                error.add_note(f"Could not mark '{path}' as pending removal; no directory was removed.")
                failures.append(error)
                break
            remaining = pending

            try:
                logger.info("Removing registered installed copy at '%s'", path)
                remove_directory_or_move_to_temp(path, message_callback=message_callback)
            except Exception as error:
                try:
                    path.lstat()
                    path_was_removed = False
                except FileNotFoundError:
                    path_was_removed = True
                except OSError as inspect_error:
                    error.add_note(f"Could not inspect '{path}' after the removal error; its record remains pending: {inspect_error}")
                    failures.append(error)
                    break

                if path_was_removed:
                    remaining = [current for current in remaining if (current.folder_id, current.path) != (record.folder_id, record.path)]
                    try:
                        registry.set(self.storage.snapshot.id, remaining)
                    except Exception as registry_error:
                        error.add_note(f"The directory is absent, but its installation record could not be updated: {registry_error}")
                        failures.append(error)
                        break
                    error.add_note(f"The directory is absent and was unregistered: {path}")
                    failures.append(error)
                    continue

                restored = [InstalledCopy(current.folder_id, current.path, "installed") if (current.folder_id, current.path) == (record.folder_id, record.path) else current for current in remaining]
                try:
                    registry.set(self.storage.snapshot.id, restored)
                    remaining = restored
                except Exception as restore_error:
                    error.add_note(f"Removal state remains pending for '{path}': {restore_error}")
                    failures.append(error)
                    break
                logger.error("Failed to remove installed directory '%s': %s", path, error)
                error.add_note(f"Installed copy: {path}")
                failures.append(error)
                continue

            remaining = [current for current in remaining if (current.folder_id, current.path) != (record.folder_id, record.path)]
            try:
                registry.set(self.storage.snapshot.id, remaining)
            except Exception as error:
                error.add_note(f"The directory was removed, but its installation record could not be updated: {path}")
                failures.append(error)
                break

        if failures:
            raise ExceptionGroup("Failed to remove one or more installed copies.", failures)
        return backup

    def _existing_registered_targets(self, records: list[InstalledCopy], *, reject_invalid: bool) -> list[tuple[InstalledCopy, Path]]:
        """Select currently present real directories from a persisted install record.

        Args:
            records (list[InstalledCopy]): Persisted destinations to inspect.
            reject_invalid (bool): Raise when a present destination is not a real directory instead of skipping it.

        Returns:
            list[tuple[InstalledCopy, Path]]: Records paired with their present, non-link directory paths.

        Raises:
            NotADirectoryError: A present registered destination is not a real directory and reject_invalid is true.
        """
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
                if reject_invalid:
                    raise NotADirectoryError(f"Registered install destination '{path}' is not a real directory.")
                continue
            targets.append((record, path))
        return targets

    @staticmethod
    def _backup_associations(targets: list[tuple[InstalledCopy, Path]]) -> list[SnapDirAssociation]:
        """Build an archive-only association list for the recorded local destinations.

        Args:
            targets (list[tuple[InstalledCopy, Path]]): Registered records paired with destinations selected for backup.

        Returns:
            list[SnapDirAssociation]: Archive associations using unique IDs and the selected absolute paths.
        """
        associations = []
        used_ids = set()
        for index, (record, path) in enumerate(targets):
            folder_id = record.folder_id
            if folder_id in used_ids:
                folder_id = f"{folder_id}_{hashlib.sha256(path.as_posix().encode('utf-8')).hexdigest()[:12]}"
            while folder_id in used_ids:
                folder_id += "_copy"
            used_ids.add(folder_id)
            associations.append(SnapDirAssociation(index=index, original_path=path.as_posix(), folder_id=folder_id))
        return associations
