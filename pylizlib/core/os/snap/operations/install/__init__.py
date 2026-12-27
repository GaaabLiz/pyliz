"""Staged snapshot installation and top-level merge."""

from collections.abc import Callable, Collection
from datetime import datetime
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.tree import require_no_excluded_source_directories
from pylizlib.core.os.snap.callbacks import MessageCallback, SnapshotPercentCallback
from pylizlib.core.os.snap.domain import SnapDirAssociation, Snapshot, SnapshotInstallationPlan, SnapshotOperationResult, SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.backup.service import SnapshotArchiveService
from pylizlib.core.os.snap.operations.install.planning import (
    InstallReplacement,
    build_install_journal_payload,
    build_installation_plan,
    filter_unchanged_install_entries,
    installation_plan_for,
    plan_install_merge_entries,
    plan_install_replacements,
    stage_install_copies,
    validate_install_sources,
)
from pylizlib.core.os.snap.operations.removal.service import SnapshotRemovalService
from pylizlib.core.os.snap.storage.archives.contents import verify_displaced_sources
from pylizlib.core.os.snap.storage.client_state import client_identity, local_transaction_scope
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.destinations import validate_destructive_destinations
from pylizlib.core.os.snap.storage.install_registry import InstalledCopy, InstalledCopyRegistry
from pylizlib.core.os.snap.storage.journal.install_completion import complete_local_install, installation_revision
from pylizlib.core.os.snap.storage.journal.metadata import publish_staged_metadata
from pylizlib.core.os.snap.storage.journal.models import MetadataPaths, ReplacementEntry
from pylizlib.core.os.snap.storage.journal.swaps import publish_replacements
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.transactions import (
    SnapshotTransactionJournal,
    prepare_snapshot_metadata,
    recover_storage_transactions,
)
from pylizlib.core.os.windows.security import grant_everyone_full_control


class SnapshotInstallMetadataError(RuntimeError):
    """Report that installation committed but completion metadata could not be confirmed.

    ``metadata_published`` is True when the adapter confirms that the field
    named by ``metadata_field`` was published, False when it confirms
    publication did not happen, and None when the adapter cannot report the
    publication state.

    Attributes:
        installation_completed (bool): Always True; installed content is not rolled back.
        metadata_field (str): Metadata item whose publication could not be confirmed.
        metadata_published (bool | None): Confirmed publication, confirmed absence of publication, or unknown
            outcome. The journal may complete it on recovery.
        durability_confirmed (bool | None): Adapter's directory-flush outcome, if known.
    """

    def __init__(self, metadata_published: bool | None, durability_confirmed: bool | None):
        """Store metadata outcome after successful content installation.

        Args:
            metadata_published (bool | None): Publication state reported by the adapter.
            durability_confirmed (bool | None): Durability state reported by the adapter.
        Returns:
            None: The exception retains both flags and identifies the installed content.
        """
        super().__init__("Snapshot contents were installed, but completion metadata could not be confirmed.")
        self.installation_completed = True
        self.metadata_field = "date_last_used"
        self.metadata_published = metadata_published
        self.durability_confirmed = durability_confirmed


def _adapter_publication_flags(error: Exception) -> tuple[bool | None, bool | None]:
    """Read the publication and durability outcomes of a failed adapter write.

    Args:
        error (Exception): Metadata or registry write error that may expose outcome flags.

    Returns:
        tuple[bool | None, bool | None]: Publication and durability flags. Only boolean values report a known outcome.
    """
    published = getattr(error, "published", None)
    durability_confirmed = getattr(error, "durability_confirmed", None)
    return (
        published if type(published) is bool else None,
        durability_confirmed if type(durability_confirmed) is bool else None,
    )


class SnapshotInstaller:
    """Install live copies without changing the stored snapshot data.

    Replacement and top-level merge intentionally have different recovery
    behavior. Last-used metadata is saved after the content transaction.

    Attributes:
        storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
            for this operation.
    """

    def __init__(self, storage: SnapshotStorage):
        """Use the live model and validated storage paths for this invocation.

        Args:
            storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
                for this operation.

        Returns:
            None: No return value.
        """
        self.storage = storage

    @classmethod
    def install_from_catalogue(
        cls,
        snap: Snapshot | str,
        *,
        path_catalogue: Path,
        settings: SnapshotSettings,
        load_snapshot: Callable[[str], Snapshot],
        clear_destination: bool,
        progress_callback: SnapshotPercentCallback | None,
        message_callback: MessageCallback | None,
        expected_plan: SnapshotInstallationPlan | None,
    ) -> SnapshotOperationResult:
        """Verify and install the persisted snapshot under the caller's catalogue gate.

        Args:
            snap (Snapshot | str): Snapshot ID or a previously loaded model.
            path_catalogue (Path): Catalogue root held by the caller.
            settings (SnapshotSettings): Live settings for installation and backups.
            load_snapshot (Callable): Lookup for the current persisted snapshot.
            clear_destination (bool): Replace complete directories when true, or merge their entries.
            progress_callback (SnapshotPercentCallback | None): Installation progress observer.
            message_callback (MessageCallback | None): Installation status observer.
            expected_plan (SnapshotInstallationPlan | None): Previously confirmed plan.

        Returns:
            SnapshotOperationResult: Published backup path when installation created a backup.
        """
        if expected_plan is not None:
            if path_catalogue != expected_plan.catalogue_path:
                raise ValueError("The catalogue changed. Review the folder list and try again.")
            if clear_destination != expected_plan.clear_destination:
                raise ValueError("The installation mode changed. Review the confirmation and try again.")

        snap_id = snap.id if isinstance(snap, Snapshot) else snap
        stored_snapshot = load_snapshot(snap_id)
        storage = SnapshotStorage.for_snapshot(stored_snapshot, path_catalogue, settings)
        if expected_plan is not None:
            current = installation_plan_for(storage, clear_destination) if settings.client_state_directory is not None else build_installation_plan(stored_snapshot, path_catalogue, clear_destination)
            if current.snapshot_id != expected_plan.snapshot_id or current.associations != expected_plan.associations:
                raise ValueError("The associated folders changed. Review the list and try again.")
            if current.revision != expected_plan.revision:
                raise ValueError("The snapshot changed. Review the installation and try again.")

        # The caller may hold a model loaded before the snapshot was updated.
        # Installation must use the persisted manifest that matches on-disk data.
        backup = cls(storage).install(
            settings.install_with_everyone_full_control,
            clear_destination=clear_destination,
            progress_callback=progress_callback,
            message_callback=message_callback,
            backup_path=settings.backup_path if settings.bck_before_install_enabled else None,
        )
        if isinstance(snap, Snapshot):
            snap.date_last_used = stored_snapshot.date_last_used
        return SnapshotOperationResult(backup)

    @coordinated("storage.path_catalogue")
    def install(
        self,
        enable_everyone_full_control: bool = False,
        clear_destination: bool = True,
        progress_callback=None,
        message_callback=None,
        *,
        backup_path: Path | None = None,
    ) -> Path | None:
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
            backup_path (Path | None): Pre-install archive directory when automatic backups are enabled.

        Returns:
            Path | None: Published pre-install backup when existing destinations were archived.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            SnapshotInstallMetadataError: If the directory installation committed but updating ``date_last_used``
                or the installed-destination registry failed. Temporary old copies are retained for recovery when
                replacement mode staged them, and ``metadata_field`` identifies the failed update.

        Notes:
            All copies are staged before any live replacement. Whole-root replacement and top-level merge retain
            distinct journal plans. Metadata and destination registration follow the content commit;
            SnapshotInstallMetadataError means contents remain installed and the journal may complete the updates on
            recovery.
        """
        self.storage.snapshot.validate()
        self.storage.root_path()
        recover_storage_transactions(self.storage)
        plan = installation_plan_for(self.storage, clear_destination)

        win32security, con = self._permission_backend(enable_everyone_full_control)

        logger.info("Installing snapshot id=%s associations=%s clear_destination=%s", self.storage.snapshot.id, len(self.storage.snapshot.directories), clear_destination)
        total_dirs = len(self.storage.snapshot.directories)

        report_phase(SnapshotOperationPhase.VALIDATING)
        validate_install_sources(self.storage)

        previous_date = self.storage.snapshot.date_last_used
        last_used = datetime.now()
        backup = None
        replacements = plan_install_replacements(self.storage.snapshot, paths=dict(plan.associations))
        staging_roots = [replacement.staging_dir for replacement in replacements]
        journal_payload = build_install_journal_payload(replacements, staging_roots, clear_destination)
        local_scope = local_transaction_scope(self.storage.path_catalogue, self.storage.settings, self.storage.snapshot.id)
        if local_scope is not None:
            local_scope.mkdir(parents=True, exist_ok=True)
            journal_payload.update(local_install=True, revision=installation_revision(self.storage), last_used=last_used.isoformat())
        journal = SnapshotTransactionJournal.begin(
            local_scope or self.storage.path_snapshot, "install", journal_payload, client_id=client_identity(self.storage.path_catalogue, self.storage.settings), catalogue=self.storage.path_catalogue
        )
        try:
            if local_scope is None:
                metadata_info = prepare_snapshot_metadata(
                    self.storage,
                    journal.workspace,
                    field_name="date_last_used",
                    field_value=last_used.isoformat(),
                )
                journal.update_payload(metadata=metadata_info)
            report_phase(SnapshotOperationPhase.COPYING)
            stage_install_copies(self.storage, replacements, total_dirs, progress_callback, message_callback)

            entries = journal.payload["payload"]["entries"] if clear_destination else plan_install_merge_entries(replacements)
            entries = filter_unchanged_install_entries(entries)
            journal.update_payload(entries=entries)
            if backup_path is not None and any(entry["had_original"] for entry in entries):
                archive = SnapshotArchiveService(self.storage)
                if self.storage.settings.client_state_directory is None:
                    backup = archive.create_backup_for_existing_associations(backup_path, "preinstall", message_callback)
                else:
                    associations = [
                        SnapDirAssociation(index=index, folder_id=item.folder_id, original_path=item.install_loc.as_posix()) for index, item in enumerate(replacements, 1) if item.had_original
                    ]
                    if associations:
                        backup = archive.create_backup_for_associations(backup_path, "preinstall", associations, message_callback)
            prefixes = self.storage.settings.local_source_excluded_directory_prefixes
            if backup_path is None:
                for entry in journal.payload["payload"]["entries"]:
                    require_no_excluded_source_directories(Path(entry["destination"]), prefixes, original_name=entry.get("original_name"))
            self._publish_directories(replacements, clear_destination, journal)
            if backup_path is None:
                for entry in journal.payload["payload"]["entries"]:
                    if entry["had_original"]:
                        require_no_excluded_source_directories(Path(entry["backup"]), prefixes, original_name=entry.get("original_name", Path(entry["destination"]).name))

            if backup is not None:
                self._verify_preinstall_backup(backup, journal.payload["payload"]["entries"], merge=not clear_destination)

            self._apply_windows_permissions(replacements, enable_everyone_full_control, win32security, con)
            journal.set_state("commit_decided")
        except Exception as error:
            logger.exception("Installation failed during transaction snapshot=%s journal=%s; rolling back", self.storage.snapshot.id, journal.path)
            try:
                journal.decide_rollback(self.storage)
            except Exception as rollback_error:
                logger.exception("Installation rollback is incomplete; journal retained at '%s'.", journal.path)
                error.add_note(f"Persistent recovery journal retained at '{journal.path}': {rollback_error}")
            raise

        report_phase(SnapshotOperationPhase.FINALIZING)
        if local_scope is None:
            self._complete_install_metadata(journal, metadata_info, last_used, previous_date)
        else:
            try:
                complete_local_install(self.storage, journal.payload["payload"])
                journal.set_state("committed")
            except Exception as error:
                raise SnapshotInstallMetadataError(None, None) from error
        cleanup_paths = [Path(entry["backup"]) for entry in journal.payload["payload"]["entries"] if entry["had_original"]]
        cleanup_paths.extend(staging_roots)
        journal.finalize(cleanup_paths, "Installation")
        logger.info("Installed snapshot id=%s", self.storage.snapshot.id)
        return backup

    def get_removable_paths(self) -> list[Path] | None:
        """List removable paths through the installed-copy remover.

        Returns:
            list[Path] | None: Present registered directories, or None when installation history is unknown.
        """
        return SnapshotRemovalService(self.storage).installed_copies.get_removable_paths()

    def remove_installed_copies(self, message_callback=None, *, expected_paths: Collection[Path] | None = None) -> Path | None:
        """Delegate removal of installed copies to the registry-aware service.

        Args:
            message_callback (MessageCallback | None): Optional backup and removal observer.
            expected_paths (Collection[Path] | None): Confirmed directories, if supplied.

        Returns:
            Path | None: Published archive, or None when there were no copies to remove.
        """
        return SnapshotRemovalService(self.storage).installed_copies.remove_installed_copies(message_callback=message_callback, expected_paths=expected_paths)

    def _publish_directories(self, replacements: list[InstallReplacement], clear_destination: bool, journal: SnapshotTransactionJournal) -> None:
        """Publish prepared copies using replacement or the legacy top-level merge.

        Args:
            replacements (list[InstallReplacement]): Complete ordered replacement plan, including target, staging and
                backup paths.
            clear_destination (bool): Replace entire live roots after all staging copies complete when True; False
                merges by replacing colliding top-level children and retaining unrelated ones.
            journal (SnapshotTransactionJournal): Records for whole roots or top-level entries to publish.

        Returns:
            None: No return value.

        Raises:
            FileNotFoundError: A required source, stored association or metadata entry is absent.
            FileExistsError: A destination or generated staging name already exists or changes before publication.
        """

        # Revalidate the actual planned paths after copying, before the first live replacement.
        validate_destructive_destinations(
            [(replacement.folder_id, replacement.install_loc) for replacement in replacements],
            catalogue_path=self.storage.path_catalogue,
            origin_os=self.storage.snapshot.os_created if self.storage.settings.client_state_directory is None else None,
            operation="publish installed copies",
            backup_path=self.storage.settings.backup_path,
        )

        for replacement in replacements:
            parent = replacement.install_loc.parent if clear_destination else replacement.install_loc
            parent.mkdir(parents=True, exist_ok=True)
        publish_replacements(journal)

    def _verify_preinstall_backup(self, backup: Path | None, entries: list[ReplacementEntry], *, merge: bool) -> None:
        """Check that the pre-install archive covers the entries displaced by publication.

        Args:
            backup (Path | None): Published backup, or None if there were no local copies to archive.
            entries (list[ReplacementEntry]): Journal entries for the published roots or merge children.
            merge (bool): Whether only the displaced top-level children must match the archive.

        Returns:
            None: The displaced entries are covered by the backup.

        Raises:
            SourceChangedError: A displaced entry is missing from the archive or differs from its archived contents.
        """
        names = {association.folder_id: association.directory_name for association in self.storage.snapshot.directories}
        displaced: dict[str, Path] = {}
        for entry in entries:
            if not entry["had_original"]:
                continue
            archive_member = names[entry["folder_id"]]
            if entry.get("merge_child"):
                original_name = entry.get("original_name", Path(entry["destination"]).name)
                archive_member = f"{archive_member}/{original_name}"
            displaced[archive_member] = Path(entry["backup"])

        report_phase(SnapshotOperationPhase.VERIFYING)
        verify_displaced_sources(backup, displaced, merge=merge)

    def _apply_windows_permissions(self, replacements: list[InstallReplacement], enabled: bool, win32security, con) -> None:
        """Apply opted-in Windows ACLs, logging individual failures without aborting.

        Args:
            replacements (list[InstallReplacement]): Complete ordered replacement plan, including target, staging and
                backup paths.
            enabled (bool): Whether the caller explicitly opted into the optional permission policy.
            win32security (ModuleType | None): Loaded pywin32 security API or None when disabled/unavailable.
            con (ModuleType | None): Loaded NT security constants or a compatible adapter supplying access/inheritance
                flags.

        Returns:
            None: No return value.
        """
        if enabled and win32security:
            for rb in replacements:
                install_loc = rb.install_loc
                try:
                    grant_everyone_full_control(install_loc, security_api=win32security, con=con)
                except Exception:
                    logger.exception("Failed to set permissions on installed path '%s'.", install_loc)

    def _complete_install_metadata(self, journal: SnapshotTransactionJournal, metadata_info: MetadataPaths, last_used: datetime, previous_date: datetime | None) -> None:
        """Publish last-used metadata and register installed paths after the content commit.

        Args:
            journal (SnapshotTransactionJournal): Commit-decided installation journal.
            metadata_info (MetadataPaths): Workspace-relative staged metadata filenames and the active JSON basename.
            last_used (datetime): Proposed local date_last_used for this installation.
            previous_date (datetime | None): Prior live value retained if publication fails.

        Returns:
            None: Metadata and registry are published and the journal records the committed state.

        Raises:
            SnapshotInstallMetadataError: Contents are installed, while metadata or final journal persistence failed.
                Publication flags describe the outcome.
        """
        try:
            publish_staged_metadata(self.storage, journal.workspace / metadata_info["new"])
        except Exception as error:
            metadata_published, durability_confirmed = _adapter_publication_flags(error)
            self.storage.snapshot.date_last_used = last_used if metadata_published is True else previous_date
            raise SnapshotInstallMetadataError(metadata_published, durability_confirmed) from error

        self.storage.snapshot.date_last_used = last_used
        try:
            registry_records = [InstalledCopy(record["folder_id"], Path(record["path"])) for record in journal.payload["payload"].get("installed_destinations", [])]
            InstalledCopyRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings).register(
                self.storage.snapshot.id, registry_records, installation_id=journal.payload["payload"].get("installation_id", "")
            )
            RetainedOriginalRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings).register_transaction(
                self.storage.snapshot.id,
                journal.payload["payload"].get("installation_id", "") or journal.workspace.name,
                "install",
                journal.payload["payload"].get("entries", []),
            )
        except Exception as error:
            metadata_published, durability_confirmed = _adapter_publication_flags(error)
            metadata_error = SnapshotInstallMetadataError(metadata_published, durability_confirmed)
            metadata_error.metadata_field = "installed_destinations"
            raise metadata_error from error
        try:
            journal.set_state("committed")
        except Exception as error:
            raise SnapshotInstallMetadataError(True, getattr(error, "durability_confirmed", None)) from error

    @staticmethod
    def _permission_backend(enable_everyone_full_control: bool):
        """Load optional Windows permission APIs only after explicit user opt-in.

        Args:
            enable_everyone_full_control (bool): Explicit opt-in for best-effort inheritable Everyone full-control
                ACLs on Windows; ignored elsewhere.

        Returns:
            tuple[ModuleType | None, ModuleType | None]: Security API and NT constants on opted-in Windows, otherwise
                (None, None); import failure is logged.
        """
        import sys

        if enable_everyone_full_control and sys.platform == "win32":
            try:
                import ntsecuritycon as con
                import win32security
            except ImportError:
                logger.error("pywin32 not installed, cannot set file permissions.")
                win32security = None
        else:
            win32security = None
        return win32security, con if win32security else None
