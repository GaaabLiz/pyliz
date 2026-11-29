"""Public facade for one snapshot lifecycle and its mutable storage context.

Filesystem workflows live in operations; this module retains public methods,
legacy metadata-update ordering and the small association add/remove API."""

from collections.abc import Collection
from pathlib import Path

from pylizlib.core.os.snap.domain import (
    BackupType,
    SnapEditAction,
    Snapshot,
    SnapshotSettings,
)
from pylizlib.core.os.snap.operations import legacy_associations
from pylizlib.core.os.snap.operations.archives import SnapshotArchiveService
from pylizlib.core.os.snap.operations.edits import SnapshotEditor
from pylizlib.core.os.snap.operations.install import SnapshotInstaller
from pylizlib.core.os.snap.operations.lifecycle import SnapshotLifecycle
from pylizlib.core.os.snap.operations.metadata_updates import update_metadata_fields
from pylizlib.core.os.snap.operations.sync import SnapshotSynchronizer
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import catalogue_access


class SnapshotManager:
    """Public single-snapshot facade composing independently testable operations.

    The facade retains legacy signatures, shared default settings, public paths
    and return values. Each invocation builds dependencies from current state.

    Operations hold the same catalogue gate as SnapshotCatalogue. Other threads
    or processes receive SnapshotBusyError while an operation is active. Progress
    and message observers can query metadata but cannot start modifying calls.

    Attributes:
        snapshot (Snapshot): Snapshot model used or mutated by this operation; association identities are retained
            where documented.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
        path_catalogue (Path): Catalogue root retained by this collaborator.
        path_snapshot (Path): Snapshot root captured by the manager/storage context.
        path_snapshot_json (Path): Metadata file path captured when the manager/storage context was constructed.
    """

    def __init__(
        self,
        snapshot: Snapshot,
        catalogue_path: Path,
        settings: SnapshotSettings = SnapshotSettings(),
    ):
        """Initializes a manager for a single snapshot's lifecycle.

        Args:
            snapshot (Snapshot): The `Snapshot` object to manage.
            catalogue_path (Path): The root path of the snapshot catalogue.
            settings (SnapshotSettings): Configuration settings for the manager.

        Returns:
            None: No return value.

        Notes:
            Omitting settings reuses this constructor's mutable default SnapshotSettings object. Pass a new settings
            object for independent configuration. Stored paths are captured once; later changes to snapshot.id or
            json_filename are rejected by storage checks.
        """
        self.snapshot = snapshot
        self.settings = settings
        self.path_catalogue = catalogue_path
        storage = SnapshotStorage.for_snapshot(self.snapshot, self.path_catalogue, self.settings)
        self.path_snapshot = storage.path_snapshot
        self.path_snapshot_json = storage.path_snapshot_json

    def _snapshot_root_path(self) -> Path:
        """Validate that the catalogue entry still names this snapshot root.

        Returns:
            Path: Revalidated root matching the snapshot ID captured when the manager was created.
        """
        return self._storage().root_path()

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
        """
        SnapshotLifecycle(self._storage()).create(progress_callback, message_callback, replace_existing=replace_existing)

    def delete(self, message_callback=None):
        """Deletes the snapshot's directory, propagating filesystem failures.

        Use ``SnapshotCatalogue.delete_with_result()`` to apply the catalogue's
        automatic backup settings to a deletion.

        Args:
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with catalogue_access(self.path_catalogue):
            SnapshotLifecycle(self._storage()).delete(message_callback=message_callback)

    def update_json_data_fields(self):
        """Updates the 'data' and 'date_last_modified' fields in the snapshot's JSON file.
        This method is typically called after modifying the snapshot's data dictionary.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with catalogue_access(self.path_catalogue):
            update_metadata_fields(self._storage(), ("data",), timestamp_field="date_last_modified")

    def update_json_base_fields(self):
        """Updates the basic metadata fields (name, desc, author, tags, date_modified)
        of the snapshot's JSON file.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with catalogue_access(self.path_catalogue):
            update_metadata_fields(self._storage(), ("name", "desc", "author", "tags"), timestamp_field="date_modified")

    def install_directory(self, destination_path: Path):
        """Adds a new directory to the snapshot, copying its contents into the
        snapshot's storage directory.

        Args:
            destination_path (Path): The path of the directory to add to the snapshot.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the destination_path is not a valid directory.

        Notes:
            This legacy single-association flow copies, appends the live association and saves metadata. It does not
            use the complete edit journal; failures can have different rollback effects from update_from_actions_list.
        """
        with catalogue_access(self.path_catalogue):
            legacy_associations.add_directory(self._storage(), destination_path)

    def uninstall_directory_by_folder_id(self, folder_id: str):
        """Removes a directory from the snapshot based on its folder_id.
        This deletes the directory's copy from the snapshot's storage and updates the JSON file.

        Args:
            folder_id (str): The unique ID of the folder to remove.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with catalogue_access(self.path_catalogue):
            legacy_associations.remove_directory(self._storage(), folder_id)

    def update_from_actions_list(self, edits: list[SnapEditAction], message_callback=None):
        """Plans edits by association ID against the stored metadata, then stages all
        affected copies before assigning final names. Originals remain available
        for rollback until the updated metadata has been saved.

        Args:
            edits (list[SnapEditAction]): A list of SnapEditAction objects.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with catalogue_access(self.path_catalogue):
            SnapshotEditor(self._storage()).apply(edits, message_callback=message_callback)

    def duplicate(self, message_callback=None):
        """Creates a duplicate of the current snapshot with a new ID and name.
        The entire snapshot directory is copied, and a new JSON file is created for the copy.

        Args:
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            FileNotFoundError: If the original snapshot path does not exist.
        """
        with catalogue_access(self.path_catalogue):
            SnapshotLifecycle(self._storage()).duplicate(message_callback=message_callback)

    def update_associated_dirs_from_system(self, message_callback=None):
        """Updates the snapshot's internal copy of each associated directory
        with the current version from the original system path.

        Args:
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with catalogue_access(self.path_catalogue):
            SnapshotSynchronizer(self._storage()).update_associated_dirs_from_system(message_callback=message_callback)

    def remove_installed_copies(self, message_callback=None):
        """Back up and remove only directories recorded by a completed installation.

        Args:
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            RuntimeError: Legacy installation history is unknown or a previous removal needs review.
            ExceptionGroup: One or more removals or registration updates failed; successful removals remain unregistered.
            NotADirectoryError: A registered destination is no longer a real directory.
            SnapshotIncompleteError: A selected directory cannot be completely backed up; nothing is removed.
            ValueError: Backup storage is not configured or a registered target is unsafe.
        """
        self._remove_installed_copies(message_callback=message_callback)

    def _remove_installed_copies(self, message_callback=None, *, expected_paths: Collection[Path] | None = None) -> Path | None:
        """Remove installed copies and pass the archive path to the catalogue facade.

        Args:
            message_callback (MessageCallback | None): Optional status observer.
            expected_paths (Collection[Path] | None): Confirmed removable paths, if supplied by the caller.

        Returns:
            Path | None: Published archive path when copies were backed up.
        """
        with catalogue_access(self.path_catalogue):
            return SnapshotInstaller(self._storage()).remove_installed_copies(message_callback=message_callback, expected_paths=expected_paths)

    def get_removable_paths(self) -> list[Path] | None:
        """Return registered, present install directories; None means the history is unknown.

        Returns:
            list[Path] | None: Existing registered real directories, an empty list when none are installed, or None
                when installation history is unknown.

        Raises:
            NotADirectoryError: A registered destination is no longer a real directory.
            RuntimeError: A previous removal needs review before retrying.
            ValueError: A registered destination fails path-safety validation.
            SnapshotBusyError: Another operation owns the catalogue.
        """
        with catalogue_access(self.path_catalogue):
            return SnapshotInstaller(self._storage()).get_removable_paths()

    def install(self, enable_everyone_full_control: bool = False, clear_destination: bool = True, progress_callback=None, message_callback=None):
        """Installs the snapshot's contents to their original locations on the filesystem.
        Copies are prepared and verified in staging before live destinations are replaced or merged.

        Args:
            enable_everyone_full_control (bool): If True and on Windows, it will attempt to set full control
                permissions for the 'Everyone' group on the installed directories. Defaults to False; ACL changes
                require explicit opt-in.
            clear_destination (bool): Replace entire live roots after all staging copies complete when True; False
                merges by replacing colliding top-level children and retaining unrelated ones.
            progress_callback (SnapshotPercentCallback | None): Optional observer receiving integer aggregate
                percentage from 0 through 100; return values do not cancel the operation.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If two associated install paths are the same or nested.
            SnapshotInstallMetadataError: The directory contents were installed, but completion metadata or the
                installed-destination registry could not be confirmed. Inspect ``metadata_field`` and
                ``metadata_published`` before retrying.

        Notes:
            Every association is staged before live publication. clear_destination=False performs top-level
            replacement/merge, retaining unrelated live children. SnapshotInstallMetadataError means contents are
            installed even though completion metadata or final journal persistence failed; inspect metadata_field,
            metadata_published and durability_confirmed before retrying.
        """
        with catalogue_access(self.path_catalogue):
            SnapshotInstaller(self._storage()).install(enable_everyone_full_control, clear_destination, progress_callback, message_callback)

    def create_backup(self, backup_path: Path, prefix: str, backup_type: "BackupType", is_export: bool = False, message_callback=None) -> Path:
        """Creates, verifies and atomically publishes a zip archive of the snapshot's data.
        Failures propagate to the caller so protected operations cannot continue.

        Args:
            backup_path (Path): The directory where the backup zip file will be saved.
            prefix (str): A prefix for the backup filename.
            backup_type (BackupType): The type of backup to create (associated directories or the snapshot directory).
            is_export (bool): If True, the filename will be formatted as an export.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            Path: The path of the verified, published archive.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            SnapshotIncompleteError: If an associated-directory backup is missing one or more source folders. Inspect
                ``missing_folders``.
        """
        with catalogue_access(self.path_catalogue):
            return SnapshotArchiveService(self._storage()).create_backup(backup_path, prefix, backup_type, is_export, message_callback)

    def _create_backup_for_existing_associations(self, backup_path: Path, prefix: str, message_callback=None) -> Path | None:
        """Create an AD backup for existing install destinations, or skip when none exist.

        Args:
            backup_path (Path): Directory receiving the completed archive.
            prefix (str): Prefix for the backup filename.
            message_callback (MessageCallback | None): Optional status observer.

        Returns:
            Path | None: Published archive, or None when no destination exists to protect.
        """
        with catalogue_access(self.path_catalogue):
            return SnapshotArchiveService(self._storage()).create_backup_for_existing_associations(backup_path, prefix, message_callback)

    def _storage(self) -> SnapshotStorage:
        """Build operation dependencies from the facade's current public state.

        Returns:
            SnapshotStorage: Operation context using current live model/settings and the originally captured manager
                paths.
        """
        return SnapshotStorage(self.snapshot, self.settings, self.path_catalogue, self.path_snapshot, self.path_snapshot_json)
