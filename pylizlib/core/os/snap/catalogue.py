"""Public catalogue API composing lookup, backup, transfer and snapshot services.

This facade owns backup triggers and caller-visible orchestration. Storage
scans and archive algorithms live in dedicated internal modules."""

from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Optional

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.callbacks import MessageCallback, SnapshotPercentCallback, SnapshotProgressCallback
from pylizlib.core.os.snap.domain import (
    BackupType,
    SnapEditAction,
    Snapshot,
    SnapshotBackupCleanupPlan,
    SnapshotBackupInfo,
    SnapshotCatalogueImportReport,
    SnapshotCatalogueStatistics,
    SnapshotCatalogueView,
    SnapshotComparisonReport,
    SnapshotFileComparison,
    SnapshotInstallationPlan,
    SnapshotOperationResult,
    SnapshotRestorePlan,
    SnapshotSettings,
    SnapshotSyncResult,
    SnapshotUpdateResult,
    validate_directory_component,
)
from pylizlib.core.os.snap.models.configuration import build_snapshot, configure_snapshot, get_edits_between_snapshots
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.backup.names import parse_backup_filename
from pylizlib.core.os.snap.operations.backup.service import CatalogueBackupService, SnapshotArchiveService
from pylizlib.core.os.snap.operations.catalogue.service import CatalogueReadService, collect_catalogue_statistics
from pylizlib.core.os.snap.operations.comparison import SnapshotComparisonService
from pylizlib.core.os.snap.operations.edits.service import SnapshotEditor
from pylizlib.core.os.snap.operations.install import SnapshotInstaller
from pylizlib.core.os.snap.operations.install.planning import installation_plan_for
from pylizlib.core.os.snap.operations.lifecycle import SnapshotLifecycle
from pylizlib.core.os.snap.operations.removal.service import SnapshotRemovalService
from pylizlib.core.os.snap.operations.sync import SnapshotSynchronizer, SnapshotSyncPlan
from pylizlib.core.os.snap.operations.transfers.service import CatalogueTransferService
from pylizlib.core.os.snap.operations.verification import SnapshotIntegrityVerifier
from pylizlib.core.os.snap.storage.catalogue import find_snapshot_directory
from pylizlib.core.os.snap.storage.client_paths import ClientPaths, mapped_paths_for
from pylizlib.core.os.snap.storage.client_state import client_state_root
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import catalogue_access
from pylizlib.core.os.snap.storage.install_registry import InstalledCopyRegistry
from pylizlib.core.os.snap.storage.remote import RemoteCatalogueIdentity
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginal, RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.snapshot_identity import ensure_snapshot_identity, read_snapshot_identity

if TYPE_CHECKING:
    from pylizlib.core.os.snap.searcher import SnapshotSearchParams, SnapshotSearchReport


class SnapshotCatalogue:
    """Public catalogue facade coordinating lookup, backup policy and operations.

    Paths and mutable settings are read for each invocation. Backup, transfer
    and single-snapshot services own their respective filesystem workflows.

    Operations share an exclusive catalogue gate with other threads/processes.
    Contention raises SnapshotBusyError immediately. Metadata queries inside
    progress/message observers skip active journals; observer mutations fail
    before modifying data. The persistent lock sidecar must remain in place.

    Attributes:
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
    """

    def __init__(self, path_catalogue: Path, settings: SnapshotSettings = SnapshotSettings(), *, remote_identity: RemoteCatalogueIdentity | None = None):
        """Initializes the catalogue manager for a collection of snapshots.

        Args:
            path_catalogue (Path): The root directory path for the catalogue.
            settings (SnapshotSettings): Global settings to apply to snapshots in this catalogue.
            remote_identity (RemoteCatalogueIdentity | None): Expected mounted share and persistent UUID.

        Returns:
            None: No return value.

        Notes:
            Omitting settings reuses this constructor's mutable default settings object. Managers created by this
            catalogue retain the same settings reference.
        """
        self.path_catalogue = path_catalogue
        self.settings = settings
        validate_directory_component(self.settings.json_filename, "Snapshot JSON filename")
        self.remote_identity = remote_identity
        if remote_identity is None:
            self.path_catalogue.mkdir(parents=True, exist_ok=True)
        else:
            remote_identity.verify(self.path_catalogue)
            if client_state_root(self.path_catalogue, self.settings) is None:
                raise ValueError("Remote catalogues require a private client state directory.")

    @staticmethod
    def _parse_backup_info(backup_path: Path) -> SnapshotBackupInfo:
        """Parse legacy filename hints when no embedded backup manifest is available.

        Args:
            backup_path (Path): Archive file path whose basename supplies legacy naming hints; this argument is not an
                output directory.

        Returns:
            SnapshotBackupInfo: Legacy filename hints; unknown identity/type/timestamp remain unset when not
                recognizable.
        """
        return parse_backup_filename(backup_path)

    def list_backups(self, backup_dir: Path) -> list[SnapshotBackupInfo]:
        """List every file recognized as a ZIP archive, regardless of its filename suffix.

        Args:
            backup_dir (Path): Folder containing backup archives.

        Returns:
            list[SnapshotBackupInfo]: A list of parsed backup metadata entries sorted by date (newest first).

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with self._access(write=False):
            return self._backups().list_backups(backup_dir)

    def get_backup_count(self) -> int:
        """Count ZIP archives recognized by the backup listing without inspecting archive members.

        Returns:
            int: Archive count in the configured backup directory, or zero when it is unset or missing.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue.
            OSError: The configured backup directory cannot be enumerated.
        """
        with self._access(write=False):
            return self._backups().count_backups()

    def get_restore_plan(self, backup_zip_path: Path, *, alternative_directory: Path | None = None) -> SnapshotRestorePlan:
        """Read the archive and prepare the destinations to show before a restore.

        Args:
            backup_zip_path (Path): ZIP to inspect without extracting its files.
            alternative_directory (Path | None): Existing absolute parent for new local copies.
                Only associated-directory backups support this option.

        Returns:
            SnapshotRestorePlan: Archive version, destination paths and their observed identities.

        Raises:
            ValueError: The archive or its destinations fail preflight checks.
            OSError: The archive or destination metadata cannot be read.
        """
        with self._access():
            return self._backups().get_restore_plan(backup_zip_path, alternative_directory=alternative_directory)

    def restore_backup_from_plan(self, plan: SnapshotRestorePlan) -> None:
        """Restore exactly the archive and destinations the caller confirmed.

        Args:
            plan (SnapshotRestorePlan): Preview returned by get_restore_plan.

        Returns:
            None: The operation completes without a return value.

        Raises:
            ValueError: The archive, catalogue, or a destination changed after planning.
            OSError: Extraction, validation or publication failed.
        """
        with self._access():
            self._backups().restore_backup_from_plan(plan)

    def restore_backup(self, backup_zip_path: Path):
        """Restores a backup using embedded archive metadata, with filename fallback
        for legacy ZIPs. Renaming a new backup does not change its interpretation.

        Args:
            backup_zip_path (Path): Path of the backup .zip archive.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the archive path is invalid, embedded metadata is not supported, or the restore cannot be
                performed.
            SnapshotIncompleteError: If an associated-directories backup is missing expected folders. Inspect
                ``missing_folders`` and ``unexpected_entries``.
            IOError: If extraction fails.
        """
        with self._access():
            self._backups().restore_backup(backup_zip_path)

    def restore_backup_with_mapping(self, backup_zip_path: Path, destination_mapping: Mapping[str, str | Path]) -> None:
        """Restore an AD backup with explicit destination overrides.

        Keys are persistent association ``folder_id`` values from the archive
        manifest. Paths not included in the mapping use their captured origin.
        This supports restoring a backup after its snapshot has been removed or
        when the original folders have moved.

        Args:
            backup_zip_path (Path): Backup archive path; embedded metadata takes precedence over legacy filename
                hints.
            destination_mapping (Mapping[str, str | Path]): Overrides keyed by stable folder_id; unmapped AD
                associations retain their archived source paths.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.

        Notes:
            Only AD archives accept mapping, including an empty mapping. Mapping does not bypass OS or destructive-
            path checks. Standalone restore requires embedded associations and origin OS; older archives missing
            either still need catalogue metadata.
        """
        with self._access():
            self._backups().restore_backup_with_mapping(backup_zip_path, destination_mapping)

    def delete_backup(self, backup_zip_path: Path):
        """Deletes a backup archive from the filesystem.

        Args:
            backup_zip_path (Path): Path of the backup .zip archive to delete.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the path is absent or is not recognized as a valid ZIP archive.
            OSError: If unlinking the existing archive fails.
        """
        with self._access():
            report_phase(SnapshotOperationPhase.PUBLISHING)
            self._backups().delete_backup(backup_zip_path)

    def get_backup_cleanup_plan(self) -> SnapshotBackupCleanupPlan:
        """List the exact managed archives to present for confirmation.

        Returns:
            SnapshotBackupCleanupPlan: A selection bound to the catalogue and backup directory.
        """
        with self._access(write=False):
            report_phase(SnapshotOperationPhase.READING)
            return self._backups().get_cleanup_plan()

    def clear_managed_backups(self, *, expected_plan: SnapshotBackupCleanupPlan | None = None) -> int:
        """Delete approved automatic backups in the configured backup directory.

        Args:
            expected_plan (SnapshotBackupCleanupPlan | None): Previously confirmed selection.
                When omitted, select backups at the start of deletion for existing callers.

        Returns:
            int: Number of backups removed.
        """
        with self._access():
            service = self._backups()
            plan = expected_plan if expected_plan is not None else service.get_cleanup_plan()
            return service.clear_confirmed_backups(plan)

    def set_catalogue_path(self, new_path: Path):
        """Sets a new path for the snapshot catalogue.
        The directory will be created if it does not exist.

        Args:
            new_path (Path): The new path for the catalogue.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            OSError: The new directory cannot be initialized; the previous path is retained.
        """
        with self._access(allow_unavailable=True):
            if self.remote_identity is None:
                new_path.mkdir(parents=True, exist_ok=True)
            else:
                self.remote_identity.verify(new_path)
            self.path_catalogue = new_path

    def add(self, snap: Snapshot, progress_callback=None, message_callback=None):
        """Adds a new snapshot to the catalogue.

        Args:
            snap (Snapshot): Snapshot model identifying the stored tree or operation target.
            progress_callback (SnapshotPercentCallback | None): Optional observer receiving integer aggregate
                percentage from 0 through 100; return values do not cancel the operation.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            FileExistsError: If the snapshot's ID is already present.
        """
        with self._access():
            self._lifecycle(snap).create(progress_callback=progress_callback, message_callback=message_callback)

    def create_snapshot(
        self,
        *,
        snap_id: str,
        name: str,
        directory_paths: Sequence[str | Path],
        desc: str = "",
        author: str = "UnknownUser",
        tags: list[str] | None = None,
        data: Mapping[str, str] | None = None,
        progress_callback: SnapshotPercentCallback | None = None,
        message_callback: MessageCallback | None = None,
    ) -> Snapshot:
        """Capture and save a snapshot from metadata and an ordered list of source paths.

        Args:
            snap_id (str): Caller-supplied catalogue ID.
            name (str): Display name.
            directory_paths (Sequence[str | Path]): Source directories in order, with one entry per filesystem identity.
            desc (str): Display description.
            author (str): Snapshot author.
            tags (list[str] | None): Initial tags, empty when omitted.
            data (Mapping[str, str] | None): Initial custom metadata.
            progress_callback (SnapshotPercentCallback | None): Observer receiving copy progress as a percentage.
            message_callback (MessageCallback | None): Observer receiving one status message at a time.

        Returns:
            Snapshot: Saved snapshot with capture metadata and newly generated association IDs.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            FileExistsError: The snapshot ID already exists.
            ValueError: Metadata, source paths or the configured association ID length is invalid.
        """
        with self._access():
            snapshot = build_snapshot(
                snap_id=snap_id,
                name=name,
                desc=desc,
                author=author,
                tags=tags,
                data=data,
                directory_paths=directory_paths,
                folder_id_length=self.settings.folder_id_length,
            )
            self.add(snapshot, progress_callback=progress_callback, message_callback=message_callback)
            return snapshot

    def delete(self, snap: Snapshot, message_callback=None):
        """Deletes a snapshot from the catalogue.

        If backup settings are enabled, a backup is created before deletion.

        Args:
            snap (Snapshot): The Snapshot object to delete.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        self.delete_with_result(snap, message_callback=message_callback)

    def delete_with_result(self, snap: Snapshot, message_callback: MessageCallback | None = None, *, require_unchanged: bool = False) -> SnapshotOperationResult:
        """Delete a stored snapshot and report its automatic backup.

        Args:
            snap (Snapshot): Snapshot to delete from the catalogue.
            message_callback (MessageCallback | None): Optional status observer.
            require_unchanged (bool): Refuse to delete a version different from the one the caller confirmed.

        Returns:
            SnapshotOperationResult: Published backup path when a backup was created.
        """
        with self._access():
            current = self._require_snapshot(snap.id)
            if require_unchanged and current != snap:
                raise ValueError("The snapshot changed. Reload it and review the deletion again.")
            lifecycle = self._lifecycle(current)
            backup_path = self.settings.backup_path if self.settings.bck_before_delete_enabled else None
            backup = lifecycle.delete(message_callback=message_callback, backup_path=backup_path)
            return SnapshotOperationResult(backup)

    def get_all(self, *, strict: bool = False) -> list[Snapshot]:
        """Retrieves all snapshots from the catalogue.

        Args:
            strict (bool): Propagate filesystem errors instead of skipping unreadable entries.

        Returns:
            list[Snapshot]: A list of Snapshot objects found in the catalogue.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.

        Notes:
            Recovery runs before scanning and may rename/delete transaction paths or complete metadata writes.
            strict=True propagates filesystem errors; malformed or domain-invalid metadata is still logged and
            skipped. Operational directories are excluded. When called by an active operation's observer,
            recovery skips that operation's journals and reads the currently published metadata.
        """
        return self._read_all(strict=strict)

    def _get_all_for_export(self) -> list[Snapshot]:
        """Require complete metadata for every candidate before exporting the catalogue.

        Returns:
            list[Snapshot]: Every candidate snapshot after recovery.
        """
        return self._read_all(require_complete=True)

    def _read_all(self, *, strict: bool = False, require_complete: bool = False) -> list[Snapshot]:
        """Recover published snapshots and read them under exclusive catalogue access.

        Args:
            strict (bool): Propagate catalogue scan I/O errors.
            require_complete (bool): Abort if any candidate snapshot cannot be read.

        Returns:
            list[Snapshot]: Recovered snapshots matching the requested read policy.
        """
        with self._access(write=False):
            return self._reader().load_catalogue_snapshots(strict=strict, require_complete=require_complete)

    def get_overview(self) -> SnapshotCatalogueView:
        """Read dashboard data with a single exclusive view of the catalogue.

        Returns:
            SnapshotCatalogueView: Snapshots, statistics, the configured backup listing and unreadable snapshot paths.
        """
        with self._access(write=False):
            reader = self._reader()
            unreadable_snapshots: list[tuple[Path, str]] = []
            snapshots = reader.load_catalogue_snapshots(unreadable_snapshots=unreadable_snapshots)
            return reader.collect_catalogue_overview(
                snapshots,
                unreadable_snapshots=tuple(unreadable_snapshots),
                get_statistics=lambda: self.get_statistics(include_backups=False, snapshots=snapshots),
                list_backups=self.list_backups,
            )

    def get_snapshot_count(self, *, strict: bool = False) -> int:
        """Count published snapshots using the same metadata and recovery rules as get_all().

        Args:
            strict (bool): Propagate filesystem errors when reading catalogue metadata.

        Returns:
            int: Number of snapshots with valid metadata, without scanning association trees or backups.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue.
            OSError: Catalogue storage cannot be read during recovery or strict metadata loading.
        """
        return len(self.get_all(strict=strict))

    def get_statistics(self, *, include_backups: bool = True, strict: bool = False, snapshots: list[Snapshot] | None = None) -> SnapshotCatalogueStatistics:
        """Summarize the published contents of this catalogue after normal snapshot recovery.

        Args:
            include_backups (bool): Count recognized ZIP archives in the configured backup directory. False skips
                all backup I/O and sets backup_count to None.
            strict (bool): Propagate filesystem errors when reading catalogue metadata, as in get_all().
            snapshots (list[Snapshot] | None): Previously loaded snapshots from this catalogue. When supplied,
                calculate statistics for that list without reloading catalogue metadata.

        Returns:
            SnapshotCatalogueStatistics: Counts, logical byte sizes, largest file and creation date range.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue.
            OSError: Catalogue metadata cannot be read in strict mode, a legacy association or the configured backup
                directory cannot be enumerated, or recovery cannot access catalogue storage.
            ValueError: A legacy association contains an unsafe path or a link.

        Notes:
            Counts and byte sizes describe captured association data. Metadata files, backup archives and
            operational directories are outside those totals. Validated manifests supply captured sizes without
            inspecting the stored files. For legacy associations without a manifest, the stored copy is measured
            using file metadata. Legacy scanning errors propagate even in tolerant catalogue mode.
        """
        with self._access(write=False):
            if snapshots is None:
                snapshots = self.get_all(strict=strict)
            backup_count = self._backups().count_backups() if include_backups else None
            return collect_catalogue_statistics(self.path_catalogue, snapshots, backup_count)

    def get_by_id(self, snap_id: str) -> Optional[Snapshot]:
        """Retrieves a single snapshot from the catalogue by its ID.

        Args:
            snap_id (str): The ID of the snapshot to retrieve.

        Returns:
            Optional[Snapshot]: The Snapshot object if found, otherwise None.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.

        Notes:
            Recovery runs before direct O(1)-style lookup and may modify stored data or raise. The subsequent per-
            entry metadata lookup logs malformed/unreadable entries and returns None. Observer reentry skips
            the current operation's journals instead of treating them as abandoned work.
        """
        with self._access(write=False):
            return self._reader().load_snapshot_by_id(snap_id)

    def snapshot_identity(self, snap_id: str, *, provision: bool = False) -> str | None:
        """Read a snapshot incarnation token under the catalogue lock.

        Provisioning gives an older snapshot a token if none exists. Reads used
        to verify a previously captured token must leave ``provision`` false,
        so a missing token is never mistaken for the original snapshot.

        Args:
            snap_id (str): Functional ID of the current snapshot.
            provision (bool): Persist an identity for a legacy snapshot if absent.

        Returns:
            str | None: Stable identity, or None when absent or the snapshot is missing.

        Raises:
            ValueError: Identity storage is malformed or unsafe.
        """
        with self._access():
            snapshot = self.get_by_id(snap_id)
            if snapshot is None:
                return None
            root = find_snapshot_directory(self.path_catalogue, snapshot, self.settings)
            if root is None:
                return None
            return ensure_snapshot_identity(root) if provision else read_snapshot_identity(root)

    def installation_identity(self, snap_id: str, folder_id: str, path: Path) -> str | None:
        """Return the current generation for an installed folder owned by this snapshot.

        Legacy records lack a generation and cannot verify an installation event.
        The lookup uses this client's registry and the catalogue lock.

        Args:
            snap_id (str): Snapshot identity owning the installed folder.
            folder_id (str): Association identity recorded during installation.
            path (Path): Destination path whose ownership and generation are checked.

        Returns:
            str | None: Installation generation, or None when ownership cannot be verified.
        """
        with self._access(write=False):
            registry = InstalledCopyRegistry.for_catalogue(self.path_catalogue, self.settings)
            records = registry.get(snap_id, require_unique=True) or ()
            return next(
                (record.installation_id for record in records if record.folder_id == folder_id and record.path == path and record.state == "installed" and record.installation_id),
                None,
            )

    def verify_snapshot_integrity(self, snap_id: str) -> None:
        """Verify the stored association trees against their captured manifests.

        Args:
            snap_id (str): ID of the snapshot stored in this catalogue.

        Returns:
            None: Every stored association matches its recorded integrity manifest.

        Raises:
            SnapshotIntegrityError: A manifest is missing or stored content differs from its manifest.
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            OSError: Stored content cannot be read completely.
            ValueError: The snapshot or stored paths are invalid or unsafe.

        Notes:
            Verification reads the stored copies, not the current local source folders. Legacy associations without
            an integrity manifest cannot be verified and cause SnapshotIntegrityError. Wrap this method with
            run_snapshot_operation() to receive the live VERIFYING phase and percentage updates.
        """
        with self._access(write=False):
            snapshot = self._require_snapshot(snap_id)
            SnapshotIntegrityVerifier(self._storage(snapshot)).verify()

    def update_snapshot(
        self,
        snap_id: str,
        *,
        name: str | None = None,
        desc: str | None = None,
        tags: list[str] | None = None,
        directory_paths: Sequence[str | Path] | None = None,
        data_updates: Mapping[str, str] | None = None,
        data_remove: Sequence[str] = (),
        message_callback: MessageCallback | None = None,
    ) -> Snapshot:
        """Apply a partial update to the current stored snapshot using the normal edit and backup workflow.

        Args:
            snap_id (str): ID of the snapshot to edit.
            name (str | None): Replacement name; None preserves the current value.
            desc (str | None): Replacement description; None preserves it, an empty string clears it.
            tags (list[str] | None): Replacement tags; None preserves them, an empty list clears them.
            directory_paths (Sequence[str | Path] | None): Complete ordered source list when supplied, including an
                empty list to remove all associations. None leaves associations and their indexes unchanged.
                Paths that identify the same retained directories keep the stored spelling, IDs, and capture metadata.
            data_updates (Mapping[str, str] | None): Custom values to add or replace. Unspecified keys are preserved.
            data_remove (Sequence[str]): Custom keys to remove, ignoring missing keys. Updates take precedence
                when a key is present in both arguments.
            message_callback (MessageCallback | None): Observer receiving one status message at a time.

        Returns:
            Snapshot: Saved snapshot after the edit, including capture metadata for new associations.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: The snapshot cannot be loaded, a field is invalid, or a path is duplicated or ambiguous.
        """
        return self.update_snapshot_with_result(
            snap_id,
            name=name,
            desc=desc,
            tags=tags,
            directory_paths=directory_paths,
            data_updates=data_updates,
            data_remove=data_remove,
            message_callback=message_callback,
        ).snapshot

    def update_snapshot_with_result(
        self,
        snap_id: str,
        *,
        name: str | None = None,
        desc: str | None = None,
        tags: list[str] | None = None,
        directory_paths: Sequence[str | Path] | None = None,
        data_updates: Mapping[str, str] | None = None,
        data_remove: Sequence[str] = (),
        message_callback: MessageCallback | None = None,
        expected_snapshot: Snapshot | None = None,
    ) -> SnapshotUpdateResult:
        """Apply a partial update and report the saved model and the automatic backup.

        Args:
            snap_id (str): ID of the snapshot to edit.
            name (str | None): Replacement display name.
            desc (str | None): Replacement description.
            tags (list[str] | None): Replacement tags.
            directory_paths (Sequence[str | Path] | None): Complete replacement list of ordered source paths.
            data_updates (Mapping[str, str] | None): Custom values to add or replace.
            data_remove (Sequence[str]): Custom keys to remove before applying updates.
            message_callback (MessageCallback | None): Optional status observer.
            expected_snapshot (Snapshot | None): Original form values to verify before applying the edit.

        Returns:
            SnapshotUpdateResult: Saved snapshot and published backup path, if created.

        Notes:
            The field and backup rules are the same as in update_snapshot().
        """
        with self._access():
            previous = self.get_by_id(snap_id)
            if previous is None:
                raise ValueError(f"No snapshot found with ID {snap_id}")
            if expected_snapshot is not None and expected_snapshot.id != snap_id:
                raise ValueError("The confirmed snapshot does not match the edited snapshot.")
            snapshot = configure_snapshot(
                previous,
                self.settings.folder_id_length,
                name=name,
                desc=desc,
                tags=tags,
                directory_paths=directory_paths,
                data_updates=data_updates,
                data_remove=data_remove,
                expected_snapshot=expected_snapshot,
            )
            backup = self._update_snapshot_by_objs(previous, snapshot, message_callback)
            return SnapshotUpdateResult(backup_path=backup, snapshot=snapshot)

    def update_snapshot_by_objs(self, old: Snapshot, new: Snapshot, message_callback=None):
        """Updates a snapshot by comparing the old and new Snapshot objects.
        It calculates the differences and applies them.

        Args:
            old (Snapshot): The original Snapshot object.
            new (Snapshot): The new Snapshot object with the desired changes.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        self._update_snapshot_by_objs(old, new, message_callback)

    def _update_snapshot_by_objs(self, old: Snapshot, new: Snapshot, message_callback: MessageCallback | None) -> Path | None:
        """Calculate association edits and apply them under the catalogue lock.

        Args:
            old (Snapshot): Current snapshot used for the diff.
            new (Snapshot): Desired snapshot model.
            message_callback (MessageCallback | None): Optional status observer.

        Returns:
            Path | None: Published backup path, if created.
        """
        with self._access():
            edits = get_edits_between_snapshots(old, new)
            return self._update_snapshot_by_edits(new, edits, message_callback)

    def update_snapshot_by_edits(self, snap: Snapshot, edits: list[SnapEditAction], message_callback=None):
        """Updates a snapshot using a pre-computed list of edit actions.

        If backup settings are enabled, a backup is created before the update.

        Args:
            snap (Snapshot): The Snapshot object to update.
            edits (list[SnapEditAction]): A list of SnapEditAction objects to apply.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        self._update_snapshot_by_edits(snap, edits, message_callback)

    def _update_snapshot_by_edits(self, snap: Snapshot, edits: list[SnapEditAction], message_callback: MessageCallback | None) -> Path | None:
        """Run the shared backup and edit workflow.

        Args:
            snap (Snapshot): Desired snapshot model.
            edits (list[SnapEditAction]): Association edits to apply.
            message_callback (MessageCallback | None): Optional status observer.

        Returns:
            Path | None: Published backup path, if created.
        """
        with self._access():
            storage = self._storage(snap)
            backup_path = self.settings.backup_path if self.settings.bck_before_modify_enabled else None
            return SnapshotEditor(storage).apply_catalogue_edit(edits, message_callback, backup_path=backup_path)

    def duplicate_by_id(self, snap_id: str, message_callback=None):
        """Duplicates a snapshot by its ID.

        Args:
            snap_id (str): The ID of the snapshot to duplicate.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If no snapshot is found with the given ID.
        """
        with self._access():
            snapshot = self.get_by_id(snap_id)
            if snapshot is None:
                raise ValueError(f"No snapshot found with ID {snap_id}")
            self._lifecycle(snapshot).duplicate(message_callback=message_callback)

    def export_assoc_dirs(self, snap_id: str, destination_path: Path, message_callback=None):
        """Exports the associated directories of a snapshot to a zip file.

        Args:
            snap_id (str): The ID of the snapshot to export.
            destination_path (Path): The folder where the exported zip file will be saved.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            SnapshotIncompleteError: If any associated source folder is missing. Inspect ``missing_folders``.
        """
        with self._access():
            storage = self._storage(self._require_snapshot(snap_id))
            SnapshotArchiveService(storage).create_backup(destination_path, "export", BackupType.ASSOCIATED_DIRECTORIES, is_export=True, message_callback=message_callback)

    def export_captured_assoc_dirs(self, snap_id: str, destination_path: Path, message_callback: MessageCallback | None = None) -> None:
        """Export the captured copies as an associated-directory ZIP.

        Args:
            snap_id (str): ID of the stored snapshot to export.
            destination_path (Path): Folder receiving the completed archive.
            message_callback (MessageCallback | None): Optional per-entry status observer.

        Returns:
            None: The associated-directory archive is written to destination_path.

        Raises:
            SnapshotIncompleteError: A declared captured directory is missing.
            SnapshotBusyError: Another operation owns the catalogue.
        """
        with self._access():
            storage = self._storage(self._require_snapshot(snap_id))
            SnapshotArchiveService(storage).export_captured_associations(destination_path, message_callback)

    def export_snapshot(self, snap_id: str, destination_path: Path, message_callback=None):
        """Exports the entire snapshot directory (the internal backup) to a zip file.

        Args:
            snap_id (str): The ID of the snapshot to export.
            destination_path (Path): The folder where the exported zip file will be saved.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with self._access():
            storage = self._storage(self._require_snapshot(snap_id))
            SnapshotArchiveService(storage).create_backup(destination_path, "export_snap", BackupType.SNAPSHOT_DIRECTORY, is_export=True, message_callback=message_callback)

    def export_catalogue(self, destination_path: Path, file_name: str = "catalogue_export.zip"):
        """Export the catalogue after verifying the completed ZIP against captured manifests.

        Args:
            destination_path (Path): The folder where the exported zip file will be saved.
            file_name (str): The name for the output zip file.

        Returns:
            Path | None: Published ZIP path, or None when the catalogue has no snapshots.

        Raises:
            OSError: A catalogue entry or its metadata cannot be read.
            ValueError: A candidate snapshot has invalid metadata or a mismatched ID.
            SnapshotIntegrityError: An archived snapshot differs from its recorded manifest.
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with self._access():
            return self._transfers().export_catalogue(destination_path, file_name)

    def import_catalogue(self, zip_path: Path):
        """Imports all snapshots from a catalogue zip file, skipping existing ones.

        Args:
            zip_path (Path): The path to the catalogue .zip file.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the provided path is not a valid .zip file.
            IOError: If the zip file fails to extract.
        """
        self.import_catalogue_with_report(zip_path)

    def import_catalogue_with_report(self, zip_path: Path) -> SnapshotCatalogueImportReport:
        """Import a batch and report every snapshot imported, skipped or failed.

        Args:
            zip_path (Path): ZIP export of a snapshot catalogue.

        Returns:
            SnapshotCatalogueImportReport: Outcomes of the individual archive directories.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: The ZIP is invalid or contains operational transaction storage.
            OSError: The archive cannot be extracted.
        """
        with self._access():
            return self._transfers().import_catalogue_with_report(zip_path)

    def import_snapshot(self, zip_path: Path):
        """Imports a snapshot from a zip file into the catalogue.

        Args:
            zip_path (Path): The path to the .zip file to import.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the path is not a valid zip file, if the zip is corrupted, if the snapshot.json is missing,
                or if a snapshot with the same ID already exists.
            IOError: If the zip file fails to extract.
        """
        with self._access():
            self._transfers().import_snapshot(zip_path)

    def update_assoc_with_installed(self, snap_id: str, message_callback=None):
        """Updates the snapshot's internal copy of associated directories
        with the current state of those directories on the filesystem.

        Args:
            snap_id (str): Snapshot ID identifying the catalogue entry, rather than its display name.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        self.sync_with_result(snap_id, message_callback=message_callback)

    def get_sync_plan(
        self,
        snap_id: str,
        *,
        additional_excluded_source_entries: Collection[tuple[Path, int, int]] = (),
    ) -> SnapshotSyncPlan:
        """Read live sources and their impact on the snapshot for confirmation.

        Args:
            snap_id (str): ID of the snapshot whose stored copies would be updated.
            additional_excluded_source_entries (Collection[tuple[Path, int, int]]): Exact retained paths and
                filesystem identities to omit from source inspection.

        Returns:
            SnapshotSyncPlan: Current sources, exclusions and paths that would empty a populated stored copy.
        """
        with self._access(write=False):
            return self._synchronizer(snap_id).get_plan(additional_excluded_source_entries)

    def sync_with_result(
        self,
        snap_id: str,
        message_callback: MessageCallback | None = None,
        *,
        expected_plan: SnapshotSyncPlan | None = None,
        backup_before_update: bool = False,
        additional_excluded_source_entries: Collection[tuple[Path, int, int]] | None = None,
    ) -> SnapshotSyncResult:
        """Capture local folders and report any pre-update archives.

        Args:
            snap_id (str): ID of the snapshot whose stored copies are updated.
            message_callback (MessageCallback | None): Optional status observer.
            expected_plan (SnapshotSyncPlan | None): Previously confirmed plan, required to empty a populated
                copy.
            backup_before_update (bool): Archive existing live folders and the stored snapshot before copying.
            additional_excluded_source_entries (Collection[tuple[Path, int, int]] | None): Exact retained paths and
                filesystem identities to omit from source inspection and capture. A supplied plan carries these
                exclusions forward when this argument is omitted.

        Returns:
            SnapshotSyncResult: Published stored-snapshot and local-folder archives, if created.
        """
        with self._access():
            return self._synchronizer(snap_id).apply_catalogue_sync(
                message_callback,
                expected_plan=expected_plan,
                backup_before_update=backup_before_update,
                additional_excluded_source_entries=additional_excluded_source_entries,
            )

    def get_associated_paths_for_removal(self, snap_id: str) -> list[Path]:
        """List the existing local directories associated with a snapshot for removal confirmation.

        Args:
            snap_id (str): Snapshot whose associated local directories should be listed.

        Returns:
            list[Path]: Validated local directory paths in association order.
        """
        with self._access(write=False):
            snapshot = self._require_snapshot(snap_id)
            storage = self._storage(snapshot)
            return [path for _, path in SnapshotRemovalService(storage).existing_associations()]

    def remove_associated_paths(
        self,
        snap_id: str,
        *,
        expected_paths: Collection[Path],
        verify_backup: bool = False,
        expected_catalogue_path: Path | None = None,
        message_callback: MessageCallback | None = None,
    ) -> Path | None:
        """Back up and transactionally remove the confirmed local association paths.

        Args:
            snap_id (str): Snapshot whose associated directories should be removed.
            expected_paths (Collection[Path]): Exact paths returned for confirmation.
            verify_backup (bool): Compare the backed-up contents with the directories moved for removal.
            expected_catalogue_path (Path | None): Catalogue used to confirm removal.
            message_callback (MessageCallback | None): Optional callback for backup progress messages.

        Returns:
            Path | None: Published backup ZIP, or None if no directories were confirmed or remain.

        Raises:
            SourceChangedError: A displaced directory differs from its backup and the removal was rolled back.
            ValueError: The confirmed paths changed, a path is unsafe, or backup storage is unset.
            SnapshotBusyError: Another operation owns the catalogue.
        """
        with self._access():
            if expected_catalogue_path is not None and self.path_catalogue != expected_catalogue_path:
                raise ValueError("The catalogue changed. Review the folder list and try again.")
            snapshot = self._require_snapshot(snap_id)
            storage = self._storage(snapshot)
            return SnapshotRemovalService(storage).remove_confirmed_associations(expected_paths, verify_backup=verify_backup, message_callback=message_callback)

    def remove_installed_copies(self, snap_id: str, message_callback=None):
        """Removes the installed copies of a snapshot's associated directories from the system.

        Args:
            snap_id (str): The ID of the snapshot whose installed copies should be removed.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            RuntimeError: Legacy installation history is unknown or a previous removal needs review.
            ExceptionGroup: One or more removals or registration updates failed; successful removals stay unregistered.
            NotADirectoryError: A registered destination is no longer a real directory.
            SnapshotIncompleteError: A selected directory cannot be completely backed up; nothing is removed.
            ValueError: Backup storage is not configured or a registered destination is unsafe.
        """
        self.remove_installed_copies_with_result(snap_id, message_callback=message_callback)

    def remove_installed_copies_with_result(
        self,
        snap_id: str,
        message_callback: MessageCallback | None = None,
        *,
        expected_paths: Collection[Path] | None = None,
        verify_backup: bool = False,
    ) -> SnapshotOperationResult:
        """Remove registered copies and report the backup of their current state.

        Args:
            snap_id (str): ID of the snapshot whose installed copies are removed.
            message_callback (MessageCallback | None): Optional status observer.
            expected_paths (Collection[Path] | None): Exact set previously confirmed by the caller. None uses the
                current registered destinations without a separate confirmation.
            verify_backup (bool): Compare the published archive with the live directories before removal.

        Returns:
            SnapshotOperationResult: Published backup path, or no path when there are no copies to remove.

        Raises:
            ValueError: A snapshot with confirmed destinations is missing or its removable paths have changed.
            SourceChangedError: A live directory differs from its published backup; removal is cancelled.
        """
        with self._access():
            snap = self.get_by_id(snap_id)
            if not snap:
                if expected_paths is not None:
                    raise ValueError(f"No snapshot found with ID {snap_id}.")
                logger.warning(f"Snapshot with ID '{snap_id}' not found. Cannot remove installed copies.")
                return SnapshotOperationResult(None)
            storage = self._storage(snap)
            backup = SnapshotRemovalService(storage).installed_copies.remove_installed_copies(
                message_callback=message_callback,
                expected_paths=expected_paths,
                verify_backup=verify_backup,
            )
            return SnapshotOperationResult(backup)

    def get_removable_paths(self, snap_id: str) -> list[Path] | None:
        """Return currently removable installed paths; None marks an untracked legacy snapshot.

        Args:
            snap_id (str): Snapshot ID identifying the catalogue entry.

        Returns:
            list[Path] | None: Existing registered real directories, an empty list when none are installed, or None
                when installation history is unknown.

        Raises:
            NotADirectoryError: A registered destination is no longer a real directory.
            ValueError: Snapshot does not exist or a registered destination fails safety validation.
            RuntimeError: A removal was interrupted and its backup needs review before retrying.
            SnapshotBusyError: Another operation owns the catalogue.
        """
        with self._access():
            snap = self.get_by_id(snap_id)
            if snap is None:
                raise ValueError(f"No snapshot found with ID {snap_id}.")
            storage = self._storage(snap)
            return SnapshotRemovalService(storage).installed_copies.get_removable_paths()

    def install(self, snap: Snapshot, clear_destination: bool = True, progress_callback=None, message_callback=None):
        """Installs a snapshot's contents to their original target locations.

        If backup settings are enabled, existing target locations are backed up first. Missing destinations are
        omitted from this preliminary archive and recreated by installation.

        Args:
            snap (Snapshot): The Snapshot object to install.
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
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.

        Notes:
            The selected snapshot is resolved through recovery-aware lookup, then installed using the current shared
            settings. Every copy is staged first. clear_destination=False retains unrelated top-level children. A
            post-commit SnapshotInstallMetadataError reports installed contents with incomplete metadata confirmation.
        """
        self.install_with_result(snap, clear_destination=clear_destination, progress_callback=progress_callback, message_callback=message_callback)

    def get_client_paths(self, snap_id: str) -> dict[str, Path]:
        """Return the current client's local paths keyed by snapshot folder ID.

        Args:
            snap_id (str): Snapshot whose per-client mapping is requested.

        Returns:
            dict[str, Path]: Known local paths keyed by stable folder ID; absent mappings are omitted.
        """
        with self._access(write=False):
            storage = SnapshotStorage.for_snapshot(self._require_snapshot(snap_id), self.path_catalogue, self.settings)
            return ClientPaths(storage).read()

    def set_client_paths(self, snap_id: str, paths: dict[str, Path]) -> None:
        """Replace only the current client's folder mapping for a stored snapshot.

        Args:
            snap_id (str): Snapshot whose per-client mapping is replaced.
            paths (dict[str, Path]): Absolute local destinations keyed by stable folder ID.

        Returns:
            None: The complete supplied mapping is persisted atomically.

        Raises:
            ValueError: A mapping contains an unknown folder ID or an unsafe destination.
        """
        with self._access():
            storage = SnapshotStorage.for_snapshot(self._require_snapshot(snap_id), self.path_catalogue, self.settings)
            ClientPaths(storage).write(paths)

    def get_installation_plan(self, snap_id: str, *, clear_destination: bool) -> SnapshotInstallationPlan:
        """Validate the current destinations before preparing an installation confirmation.

        Args:
            snap_id (str): ID of the snapshot to install.
            clear_destination (bool): Requested replacement or merge policy.

        Returns:
            SnapshotInstallationPlan: Validated destinations and mode to show to the caller.

        Raises:
            ValueError: A destination is unsafe or overlaps another destination, the catalogue or backups.
            RuntimeError: The snapshot was created on a different operating system.
            NotADirectoryError: An existing destination is not a directory.

        Notes:
            Installation validates the destinations again, since local filesystem entries may change after confirmation.
        """
        with self._access(write=False):
            snapshot = self._require_snapshot(snap_id)
            return installation_plan_for(SnapshotStorage.for_snapshot(snapshot, self.path_catalogue, self.settings), clear_destination)

    def install_with_result(
        self,
        snap: Snapshot | str,
        clear_destination: bool = True,
        progress_callback: SnapshotPercentCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        expected_plan: SnapshotInstallationPlan | None = None,
    ) -> SnapshotOperationResult:
        """Install a snapshot and report the published backup of existing targets.

        Args:
            snap (Snapshot | str): Snapshot or ID whose latest stored contents are installed.
            clear_destination (bool): Replace the target roots when True, or merge their top-level entries when False.
            progress_callback (SnapshotPercentCallback | None): Optional percentage observer.
            message_callback (MessageCallback | None): Optional status observer.
            expected_plan (SnapshotInstallationPlan | None): The plan confirmed by the caller.

        Returns:
            SnapshotOperationResult: Published backup path when a backup was created. Missing targets are omitted.

        Raises:
            SourceChangedError: A displaced entry changed after the backup was written; the installation is rolled back.
        """
        with self._access():
            return SnapshotInstaller.install_from_catalogue(
                snap,
                path_catalogue=self.path_catalogue,
                settings=self.settings,
                load_snapshot=self._require_snapshot,
                clear_destination=clear_destination,
                progress_callback=progress_callback,
                message_callback=message_callback,
                expected_plan=expected_plan,
            )

    def compare_snapshot_with_local(self, snap_id: str, *, include_text_previews: bool = True) -> SnapshotComparisonReport:
        """Compare a persisted snapshot's captured folders with their current local files.

        Args:
            snap_id (str): ID of the snapshot to load under catalogue access.
            include_text_previews (bool): Generate unified diffs in the folder report.

        Returns:
            SnapshotComparisonReport: Added, modified and removed files grouped by association,
                optionally including unified text diffs. A folder that cannot be read reports an
                error independently and does not produce change entries.

        Raises:
            ValueError: The snapshot cannot be loaded.
            RuntimeError: The snapshot was created on a different operating system.
            SnapshotBusyError: Another operation owns the catalogue and waiting was not requested.

        Notes:
            Comparison ignores metadata-only changes and empty directories. Moves appear as a
            removal and an addition. The read lease protects the captured trees from catalogue
            operations. External writers may still change local files during inspection.
        """
        with self._access(write=False):
            snapshot = self._require_snapshot(snap_id)
            storage = SnapshotStorage.for_snapshot(snapshot, self.path_catalogue, self.settings)
            return SnapshotComparisonService().compare(snapshot, self.path_catalogue, include_text_previews=include_text_previews, paths=mapped_paths_for(storage))

    def compare_snapshot_file_with_local(self, snap_id: str, folder_id: str, relative_path: str) -> SnapshotFileComparison:
        """Compare a captured file and its current local version for display.

        Args:
            snap_id (str): ID of the persisted snapshot.
            folder_id (str): Stable identifier of its associated folder.
            relative_path (str): POSIX path of a file below the associated folder.

        Returns:
            SnapshotFileComparison: Aligned text rows or a status for binary, oversized or text-identical versions.

        Raises:
            ValueError: The snapshot, association or relative path is invalid.
            OSError: One of the files cannot be read or changes while being read.
            RuntimeError: The snapshot was created on a different operating system.
            SnapshotBusyError: Another operation owns the catalogue and waiting was not requested.
        """
        with self._access(write=False):
            snapshot = self._require_snapshot(snap_id)
            storage = SnapshotStorage.for_snapshot(snapshot, self.path_catalogue, self.settings)
            return SnapshotComparisonService().compare_file(snapshot, self.path_catalogue, folder_id, relative_path, paths=mapped_paths_for(storage))

    def search_snapshot(
        self,
        snap_id: str,
        params: "SnapshotSearchParams",
        *,
        on_progress: SnapshotProgressCallback | None = None,
    ) -> "SnapshotSearchReport":
        """Search the current stored snapshot and report cancellation or limits.

        Args:
            snap_id (str): ID of the persisted snapshot.
            params (SnapshotSearchParams): Query, target and search limits.
            on_progress (SnapshotProgressCallback | None): Observer that can cancel the scan by returning False.

        Returns:
            SnapshotSearchReport: Results and any cancellation or limit reached.

        Raises:
            ValueError: The regex is invalid or the stored tree is unsafe.
            FileNotFoundError: The snapshot cannot be loaded.
            SnapshotBusyError: Another operation owns the catalogue and waiting was not requested.
        """
        from pylizlib.core.os.snap.operations.search.service import SnapshotSearchService

        service = SnapshotSearchService(self.get_snap_directory_path, lambda: self._access(write=False), load_snapshot=self.get_by_id)
        return service.search_with_report(snap_id, params, on_progress)

    def exists(self, snap_id: str) -> bool:
        """Checks if a snapshot with the given ID exists in the catalogue.

        Args:
            snap_id (str): The ID of the snapshot to check.

        Returns:
            bool: True if the snapshot exists, False otherwise.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.

        Notes:
            This is a metadata-based lookup, not a pure path-existence predicate. Recovery runs first and may perform
            writes or raise; an existing but invalid directory does not count as a snapshot.
        """
        with self._access(write=False):
            return self.get_by_id(snap_id) is not None

    def get_snap_directory_path(self, snap: Snapshot) -> Path | None:
        """Gets the filesystem path to a snapshot's storage directory.

        Args:
            snap (Snapshot): The Snapshot object.

        Returns:
            Path | None: The Path to the snapshot's directory, or None if the snapshot doesn't exist. The supplied
                snapshot is treated as already loaded. The method checks its contained directory and metadata entry
                without decoding the JSON again.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with self._access(write=False):
            report_phase(SnapshotOperationPhase.READING)
            return find_snapshot_directory(self.path_catalogue, snap, self.settings)

    def list_retained_originals(self) -> tuple[RetainedOriginal, ...]:
        """List retained originals owned by this client and still at their recorded identity.

        The records describe copies preserved after a published snapshot operation,
        including a deletion tombstone when a previous manual deletion was interrupted.
        Their contents are not scanned, so this query stays inexpensive for large trees.

        Returns:
            tuple[RetainedOriginal, ...]: Locally owned retained copies available for review.

        Raises:
            SnapshotBusyError: Another catalogue operation owns the storage gate.
            ValueError: The retained-original registry is malformed.
        """
        with self._access(write=False):
            report_phase(SnapshotOperationPhase.READING)
            return RetainedOriginalRegistry.for_catalogue(self.path_catalogue, self.settings).active_records()

    def inspect_retained_originals(self) -> tuple[RetainedOriginal, ...]:
        """List retained-original references with freshly checked filesystem statuses.

        Unlike :meth:`list_retained_originals`, this includes records whose paths
        are missing, unavailable or now identify another entry. Statuses are
        recalculated on every call, so calling this method again rechecks paths
        after a drive is remounted or permissions change.

        Returns:
            tuple[RetainedOriginal, ...]: All retained references owned by this client, including stale records.

        Raises:
            SnapshotBusyError: Another catalogue operation owns the storage gate.
            OSError: A registry cannot be read or an unexpected filesystem access error occurs.
            ValueError: The retained-original registry is malformed.
        """
        with self._access(write=False):
            report_phase(SnapshotOperationPhase.READING)
            return RetainedOriginalRegistry.for_catalogue(self.path_catalogue, self.settings).inspect_records()

    def delete_retained_original(self, record_id: str, *, validate_removal: Callable[[Path], None] | None = None) -> None:
        """Delete one explicitly selected retained original after validating its identity.

        Deletion is deliberately manual. The registry records a unique same-directory
        tombstone before moving data, so retrying after an interrupted removal resumes
        only that exact retained entry and cannot delete a user entry that reused its name.

        Args:
            record_id (str): Stable identifier returned by :meth:`list_retained_originals`.
            validate_removal (Callable | None): Optional check for independently managed data. Raise
                to stop removal. The check receives the verified path, including on tombstone retries.

        Returns:
            None: After the selected retained copy and its registry entry are removed.

        Raises:
            KeyError: The selected retained-original record is absent.
            SnapshotBusyError: Another catalogue operation owns the storage gate.
            OSError: A filesystem or registry write operation fails.
            ValueError: The selected path changed identity or its record is invalid.
        """
        with self._access(write=True):
            RetainedOriginalRegistry.for_catalogue(self.path_catalogue, self.settings).delete(record_id, validate_removal=validate_removal)

    def forget_retained_original_reference(self, record_id: str) -> None:
        """Remove a stale registry reference while leaving every filesystem entry untouched.

        Use this for a missing, inaccessible or identity-changed entry returned by
        :meth:`inspect_retained_originals`. A still-valid retained copy must be
        removed through :meth:`delete_retained_original` instead.

        Args:
            record_id (str): Stable identifier returned by :meth:`inspect_retained_originals`.

        Returns:
            None: After the stale record is removed from the local and shared registries.

        Raises:
            KeyError: The selected retained-original reference is absent.
            SnapshotBusyError: Another catalogue operation owns the storage gate.
            OSError: A registry update failed; retrying the same identifier is safe.
            ValueError: The reference is owned by another client or still identifies a retained copy.
        """
        with self._access(write=True):
            RetainedOriginalRegistry.for_catalogue(self.path_catalogue, self.settings).forget_reference(record_id)

    @contextmanager
    def _access(self, *, write: bool = True, allow_unavailable: bool = False) -> Iterator[None]:
        """Pin the catalogue selection while acquiring and using its storage gate.

        Args:
            write (bool): Whether this call may modify catalogue data.
            allow_unavailable (bool): Allow switching away from an unavailable catalogue.

        Yields:
            None: Exclusive access to this instance's selected catalogue.

        Raises:
            ValueError: This instance switched catalogues while waiting.
        """
        path = self.path_catalogue
        verifier = self.remote_identity.verify if self.remote_identity is not None else None
        if verifier is not None and client_state_root(path, self.settings) is None:
            raise ValueError("Remote catalogues require a private client state directory.")
        with catalogue_access(path, write=write, allow_unavailable=allow_unavailable, verify_root=verifier):
            if self.path_catalogue != path:
                raise ValueError("The catalogue changed while waiting. Review the selection and try again.")
            yield

    def _reader(self) -> CatalogueReadService:
        """Bind a query service to the current catalogue selection.

        Returns:
            CatalogueReadService: Reader using the current path and settings.
        """
        return CatalogueReadService(self.path_catalogue, self.settings)

    def _backups(self) -> CatalogueBackupService:
        """Build backup dependencies from the current path, settings and lookup.

        Returns:
            CatalogueBackupService: Backup facade bound to current catalogue path, shared settings and parser/lookup
                hooks.
        """
        return CatalogueBackupService(self.path_catalogue, self.settings, self, self._parse_backup_info)

    def _transfers(self) -> CatalogueTransferService:
        """Build transfer dependencies from the current catalogue path/settings.

        Returns:
            CatalogueTransferService: Transfer coordinator bound to current catalogue path, shared settings and query
                methods.
        """
        return CatalogueTransferService(self.path_catalogue, self.settings, self)

    def _lifecycle(self, snapshot: Snapshot) -> SnapshotLifecycle:
        """Bind the selected snapshot and catalogue storage to a lifecycle operation.

        Args:
            snapshot (Snapshot): Snapshot model for the operation.

        Returns:
            SnapshotLifecycle: Lifecycle service using the catalogue's current settings and validated paths.
        """
        storage = self._storage(snapshot)
        return SnapshotLifecycle(storage)

    def _synchronizer(self, snap_id: str) -> SnapshotSynchronizer:
        """Bind synchronization to the selected snapshot's stored paths.

        Args:
            snap_id (str): ID of an existing snapshot in this catalogue.

        Returns:
            SnapshotSynchronizer: Synchronizer bound to the stored model and current settings.
        """
        snapshot = self._require_snapshot(snap_id)
        return SnapshotSynchronizer(self._storage(snapshot))

    def _storage(self, snapshot: Snapshot) -> SnapshotStorage:
        """Bind validated storage for a snapshot under the current catalogue.

        Args:
            snapshot (Snapshot): Model selected for the operation.

        Returns:
            SnapshotStorage: Storage bound to the current path and settings.
        """
        return SnapshotStorage.for_snapshot(snapshot, self.path_catalogue, self.settings)

    def _require_snapshot(self, snap_id: str) -> Snapshot:
        """Resolve an ID for operations whose existing contract rejects absence.

        Args:
            snap_id (str): Snapshot ID identifying the catalogue entry, rather than its display name.

        Returns:
            Snapshot: Existing validated snapshot; absence raises ValueError under the operation facade contract.

        Raises:
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
        """
        snapshot = self.get_by_id(snap_id)
        if not snapshot:
            raise ValueError(f"No snapshot found with ID {snap_id}")
        return snapshot
