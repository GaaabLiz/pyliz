"""Synchronize stored snapshot associations from their live system directories."""

import hashlib
import shutil
import stat
from collections.abc import Collection
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from pylizlib.core.data.gen import gen_random_string
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.tree import exclude_source_directories
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.callbacks import MessageCallback
from pylizlib.core.os.snap.copy_strategy import SourceChangedError
from pylizlib.core.os.snap.domain import (
    BackupType,
    SnapDirAssociation,
    SnapshotSyncResult,
)
from pylizlib.core.os.snap.integrity import IntegrityManifest
from pylizlib.core.os.snap.models.state import CapturedContentState
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.backup.service import SnapshotArchiveService
from pylizlib.core.os.snap.operations.sync.sources import inspect_sync_sources, would_empty_copy
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import catalogue_access, coordinated
from pylizlib.core.os.snap.storage.journal.metadata import publish_staged_metadata
from pylizlib.core.os.snap.storage.journal.models import ReplacementEntry
from pylizlib.core.os.snap.storage.journal.swaps import publish_replacements
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal, prepare_snapshot_metadata, recover_storage_transactions
from pylizlib.core.os.snap.storage.tree import assert_no_symlinks


@dataclass(frozen=True)
class SnapshotSyncPlan:
    """Describe the sources and stored copies affected by a local update.

    Attributes:
        catalogue_path (Path): Catalogue selected for the update.
        snapshot_id (str): Snapshot whose associated folders will be replaced.
        sources (tuple[tuple[str, Path, int, int], ...]): Association IDs, source paths and filesystem identities.
        emptying_paths (tuple[Path, ...]): Sources that would clear a stored tree or remove all of its files.
        revision (str | None): Snapshot metadata checksum captured with per-client source paths.
        additional_excluded_source_entries (tuple[tuple[Path, int, int], ...]): Caller-supplied exact retained identities below live sources.
    """

    catalogue_path: Path
    snapshot_id: str
    sources: tuple[tuple[str, Path, int, int], ...]
    emptying_paths: tuple[Path, ...]
    revision: str | None = None
    additional_excluded_source_entries: tuple[tuple[Path, int, int], ...] = ()

    @property
    def paths(self) -> tuple[Path, ...]:
        """List source paths in association order.

        Returns:
            tuple[Path, ...]: Original paths for the confirmation dialog.
        """
        return tuple(path for _, path, _, _ in self.sources)


@dataclass(frozen=True)
class SyncReplacement:
    """Plan one source copy and the paths needed to replace the stored directory.

    Attributes:
        snapshot_copy_path (Path): Existing stored association directory replaced by synchronization.
        staging_dir (Path): Generated sibling receiving copied contents before publication.
        backup_dir (Path): Generated sibling retaining the previous copy during publication.
        dir_assoc (SnapDirAssociation): Association whose stored contents and capture metadata are updated.
        system_path (Path): Live original source read during synchronization.
        had_original (bool): Whether the stored copy existed when the replacement was planned.
    """

    snapshot_copy_path: Path
    staging_dir: Path
    backup_dir: Path
    dir_assoc: SnapDirAssociation
    system_path: Path
    had_original: bool


def _normalize_additional_exclusions(
    entries: Collection[tuple[Path, int, int]],
) -> tuple[tuple[Path, int, int], ...]:
    """Keep only caller-owned path identities that still match the filesystem.

    Args:
        entries (Collection[tuple[Path, int, int]]): Exact paths and expected device/inode identities.

    Returns:
        tuple[tuple[Path, int, int], ...]: Sorted, unique entries whose current filesystem identity matches.

    Raises:
        ValueError: An entry has an invalid shape or filesystem identity.
    """
    verified = set()
    for entry in entries:
        if not isinstance(entry, tuple) or len(entry) != 3:
            raise ValueError("An additional source exclusion must contain a path, device and inode.")
        path, device, inode = entry
        path = Path(path).absolute()
        if type(device) is not int or device < 0 or type(inode) is not int or inode <= 0:
            raise ValueError("An additional source exclusion has an invalid filesystem identity.")
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
            continue
        assert_no_link_components(path)
        if info.st_dev == device and info.st_ino == inode:
            verified.add((path, device, inode))
    return tuple(sorted(verified, key=lambda entry: (entry[0].as_posix(), entry[1], entry[2])))


class SnapshotSynchronizer:
    """Refresh stored copies from live directories with persistent crash recovery.

    Attributes:
        storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
            for this operation.
    """

    def __init__(self, storage: SnapshotStorage):
        """Use the current model, settings and protected metadata adapter.

        Args:
            storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
                for this operation.

        Returns:
            None: No return value.
        """
        self.storage = storage

    def apply_catalogue_sync(
        self,
        message_callback: MessageCallback | None,
        *,
        expected_plan: SnapshotSyncPlan | None,
        backup_before_update: bool = False,
        additional_excluded_source_entries: Collection[tuple[Path, int, int]] | None = None,
    ) -> SnapshotSyncResult:
        """Back up the requested state and refresh stored copies under one catalogue lock.

        The update rechecks the accepted plan after backup and again before publication. When
        ``backup_before_update`` is enabled, both the current stored snapshot and existing live
        association folders are archived before synchronization starts.

        Args:
            message_callback (MessageCallback | None): Status observer for the update.
            expected_plan (SnapshotSyncPlan | None): Previously approved plan, if any.
            backup_before_update (bool): Also create a live-folder archive and force the stored
                snapshot archive, regardless of the general pre-modification setting.
            additional_excluded_source_entries (Collection[tuple[Path, int, int]] | None): Extra exact retained entries omitted from
                live-source inspection and capture. When omitted, a supplied plan carries its exclusions forward.

        Returns:
            SnapshotSyncResult: Published stored-snapshot and live-folder archives, if created.
        """
        exclusions = (
            _normalize_additional_exclusions(additional_excluded_source_entries)
            if additional_excluded_source_entries is not None
            else (expected_plan.additional_excluded_source_entries if expected_plan is not None else ())
        )
        with catalogue_access(self.storage.path_catalogue):
            plan = self.check_plan(expected_plan, exclusions)
            settings = self.storage.settings
            backup_path = settings.backup_path
            snapshot_backup = None
            local_backup = None
            if backup_path is not None and (settings.bck_before_modify_enabled or backup_before_update):
                snapshot_backup = SnapshotArchiveService(self.storage).create_backup(backup_path, "beforeUpdateLocal", BackupType.SNAPSHOT_DIRECTORY)
            if backup_path is not None and backup_before_update:
                local_backup = SnapshotArchiveService(self.storage).create_backup_for_existing_associations(backup_path, "beforeUpdateLocal")
            self.update_associated_dirs_from_system(
                message_callback=message_callback,
                expected_plan=plan,
                additional_excluded_source_entries=plan.additional_excluded_source_entries,
            )
            return SnapshotSyncResult(snapshot_backup, local_backup)

    def get_plan(self, additional_excluded_source_entries: Collection[tuple[Path, int, int]] = ()) -> SnapshotSyncPlan:
        """Inspect current source roots and report which stored directories would be emptied.

        Args:
            additional_excluded_source_entries (Collection[tuple[Path, int, int]]): Extra exact retained entries omitted from live sources.

        Returns:
            SnapshotSyncPlan: Current association paths, source identities, exclusions and emptying risks.

        Raises:
            FileNotFoundError: A source is missing or is not a directory.
        """
        exclusions = _normalize_additional_exclusions(additional_excluded_source_entries)
        sources, emptying_paths = inspect_sync_sources(self.storage, exclusions)
        if _normalize_additional_exclusions(exclusions) != exclusions:
            raise SourceChangedError("A retained source exclusion changed while preparing the synchronization plan.")
        source_roots = tuple(source_path for _, source_path, _, _ in sources)
        relevant_exclusions = tuple(excluded for excluded in exclusions if any(excluded[0] != root and excluded[0].is_relative_to(root) for root in source_roots))
        revision = None
        if self.storage.settings.client_state_directory is not None:
            revision = hashlib.sha256(self.storage.metadata.read_bytes(self.storage.path_snapshot_json)).hexdigest()
        plan = SnapshotSyncPlan(
            self.storage.path_catalogue,
            self.storage.snapshot.id,
            sources,
            emptying_paths,
            revision,
            relevant_exclusions,
        )
        logger.debug(
            "Planned snapshot synchronization snapshot=%s sources=%s emptying_paths=%s",
            plan.snapshot_id,
            len(plan.sources),
            [str(path) for path in plan.emptying_paths],
        )
        return plan

    def check_plan(
        self,
        expected_plan: SnapshotSyncPlan | None,
        additional_excluded_source_entries: Collection[tuple[Path, int, int]] | None = None,
    ) -> SnapshotSyncPlan:
        """Recheck the source plan and require confirmation for emptying stored copies.

        Args:
            expected_plan (SnapshotSyncPlan | None): Plan approved by the caller, if any.
            additional_excluded_source_entries (Collection[tuple[Path, int, int]] | None): Current external exact exclusions. None
                reuses the set captured in expected_plan.

        Returns:
            SnapshotSyncPlan: Current, accepted source plan.

        Raises:
            SourceChangedError: The confirmed plan changed.
            ValueError: The update would empty a populated copy without confirmation.
        """
        exclusions = (
            _normalize_additional_exclusions(additional_excluded_source_entries)
            if additional_excluded_source_entries is not None
            else (expected_plan.additional_excluded_source_entries if expected_plan is not None else ())
        )
        current = self.get_plan(exclusions)
        if expected_plan is not None and current != expected_plan:
            logger.warning("Snapshot synchronization confirmation became stale snapshot=%s", current.snapshot_id)
            raise SourceChangedError("The local folders or the update impact changed. Review the confirmation and try again.")
        if expected_plan is None and current.emptying_paths:
            paths = ", ".join(str(path) for path in current.emptying_paths)
            logger.warning("Snapshot synchronization requires confirmation for emptying sources snapshot=%s paths=%s", current.snapshot_id, paths)
            raise ValueError(f"Empty local folders or folders containing no files would clear stored contents. Confirm the update for: {paths}")
        return current

    @coordinated("storage.path_catalogue")
    def update_associated_dirs_from_system(
        self,
        message_callback=None,
        *,
        expected_plan: SnapshotSyncPlan | None = None,
        additional_excluded_source_entries: Collection[tuple[Path, int, int]] | None = None,
    ):
        """Refresh each stored association from its live source.

        Args:
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            additional_excluded_source_entries (Collection[tuple[Path, int, int]]): Exact retained path identities to
                omit while copying live sources.
            expected_plan (SnapshotSyncPlan | None): Source plan confirmed by the caller.
            additional_excluded_source_entries (Collection[tuple[Path, int, int]] | None): Current external exact exclusions. None
                reuses the set captured in expected_plan.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            SourceChangedError: The live sources or staged copies differ from the accepted plan.

        Notes:
            Rollback before publication restores captured manifests, sizes, capture interval and date_last_modified
            only. A metadata error reporting published=True preserves the newly published state and propagates instead
            of undoing its contents.
        """
        self.storage.snapshot.validate()
        self.storage.root_path()
        recover_storage_transactions(self.storage)
        report_phase(SnapshotOperationPhase.VALIDATING)
        plan = self.check_plan(expected_plan, additional_excluded_source_entries)
        for _, path, _, _ in plan.sources:
            assert_no_symlinks(path)
        logger.info("Synchronizing snapshot id=%s associations=%s", self.storage.snapshot.id, len(self.storage.snapshot.directories))

        previous_state = CapturedContentState.capture(self.storage.snapshot)
        original_date_last_modified = self.storage.snapshot.date_last_modified
        replacements = self._plan_replacements(plan)
        journal = self._begin_sync_journal(replacements)
        try:
            self.storage.snapshot.capture_started_at = datetime.now(timezone.utc)
            self.storage.snapshot.capture_completed_at = None
            report_phase(SnapshotOperationPhase.COPYING)
            updated_manifests = self._stage_system_copies(replacements, message_callback, plan.additional_excluded_source_entries)
            self._update_model_metadata(replacements, updated_manifests)
            metadata = prepare_snapshot_metadata(self.storage, journal.workspace)
            journal.update_payload(metadata=metadata)

            # A source can disappear or expose an empty mount point during copying.
            report_phase(SnapshotOperationPhase.VERIFYING)
            self.check_plan(plan, plan.additional_excluded_source_entries)
            staged_emptying = tuple(replacement.system_path for replacement in replacements if would_empty_copy(replacement.staging_dir, replacement.snapshot_copy_path))
            if staged_emptying != plan.emptying_paths:
                raise SourceChangedError("The staged update would empty different snapshot folders. Review the confirmation and try again.")
            publish_replacements(journal)
            journal.set_state("commit_decided")
        except Exception as error:
            logger.exception("Snapshot synchronization failed during transaction snapshot=%s journal=%s; rolling back", self.storage.snapshot.id, journal.path)
            self._rollback_failed_sync(journal, previous_state, original_date_last_modified, error)
            raise

        try:
            publish_staged_metadata(self.storage, journal.workspace / metadata["new"])
        except Exception as error:
            if getattr(error, "published", False) is True:
                raise
            self._rollback_failed_sync(journal, previous_state, original_date_last_modified, error)
            raise

        journal.set_state("committed")
        journal.finalize([replacement.backup_dir for replacement in replacements] + [replacement.staging_dir for replacement in replacements], "Update from system")
        logger.info("Synchronized snapshot id=%s", self.storage.snapshot.id)

    def _plan_replacements(self, plan: SnapshotSyncPlan) -> list[SyncReplacement]:
        """Create the complete same-filesystem swap plan before copying sources.

        Args:
            plan (SnapshotSyncPlan): Confirmed per-client source paths and filesystem identities.

        Returns:
            list[SyncReplacement]: Ordered generated staging/backup/target plan; names are checked but not reserved
                against concurrent writers.

        Raises:
            FileExistsError: A destination or generated staging name already exists or changes before publication.
            FileNotFoundError: A required source, stored association or metadata entry is absent.
        """
        replacements = []
        sources = {folder_id: path for folder_id, path, _, _ in plan.sources}
        for dir_assoc in self.storage.snapshot.directories:
            snapshot_copy_path = self.storage.child_path(dir_assoc.directory_name)
            staging_dir = self.storage.child_path(f"{dir_assoc.directory_name}_staging_{gen_random_string(6)}")
            backup_dir = self.storage.child_path(f"{dir_assoc.directory_name}_bck_{gen_random_string(6)}")
            if staging_dir.exists() or backup_dir.exists():
                raise FileExistsError(f"Could not reserve sync staging names for '{snapshot_copy_path}'.")
            if not snapshot_copy_path.is_dir():
                raise FileNotFoundError(f"Snapshot association directory '{snapshot_copy_path}' is missing.")
            replacements.append(SyncReplacement(snapshot_copy_path, staging_dir, backup_dir, dir_assoc, sources[dir_assoc.folder_id], True))
        return replacements

    def _stage_system_copies(
        self,
        replacements: list[SyncReplacement],
        message_callback: MessageCallback | None,
        additional_excluded_source_entries: Collection[tuple[Path, int, int]] = (),
    ) -> dict[str, IntegrityManifest]:
        """Copy every source to staging and return the captured manifests.

        Args:
            replacements (list[SyncReplacement]): Complete ordered replacement plan, including target, staging and
                backup paths.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            additional_excluded_source_entries (Collection[tuple[Path, int, int]]): Exact retained path identities to
                omit while copying live sources.

        Returns:
            dict[str, IntegrityManifest]: Manifest of each staged copy, indexed by association ID.

        Raises:
            RuntimeError: Copying a source failed, with the copy error retained as the cause.
        """
        manifests: dict[str, IntegrityManifest] = {}
        retained = RetainedOriginalRegistry.for_catalogue(self.storage.path_catalogue, self.storage.settings)
        additional_exclusions = _normalize_additional_exclusions(additional_excluded_source_entries)
        for replacement in replacements:
            system_path = replacement.system_path
            staging_dir = replacement.staging_dir

            logger.info(f"Copying '{system_path}' to staging '{staging_dir}'")

            try:
                manifest: IntegrityManifest = {}
                manifests[replacement.dir_assoc.folder_id] = manifest
                external_exclusions = tuple(excluded[0] for excluded in additional_exclusions if excluded[0] != system_path and excluded[0].is_relative_to(system_path))
                with exclude_source_directories(
                    (system_path,),
                    self.storage.settings.local_source_excluded_directory_prefixes,
                    exact_paths=tuple(dict.fromkeys((*retained.paths_below((system_path,)), *external_exclusions))),
                ):
                    self.storage.settings.copy_strategy.copy_directory(
                        system_path,
                        staging_dir,
                        message_callback=message_callback,
                        manifest=manifest,
                    )
            except Exception as error:
                if staging_dir.exists():
                    shutil.rmtree(staging_dir)
                raise RuntimeError(f"Failed to copy system path '{system_path}' to staging '{staging_dir}': {error}") from error
        return manifests

    def _update_model_metadata(self, replacements: list[SyncReplacement], updated_manifests: dict[str, IntegrityManifest]) -> None:
        """Update in-memory manifests and sizes before staging the new JSON.

        Args:
            replacements (list[SyncReplacement]): Complete ordered replacement plan, including target, staging and
                backup paths.
            updated_manifests (dict[str, IntegrityManifest]): Newly captured integrity mappings indexed by stable
                association ID.

        Returns:
            None: No return value.
        """
        for replacement in replacements:
            dir_assoc = replacement.dir_assoc
            dir_assoc.record_captured_content(updated_manifests[dir_assoc.folder_id])

        self.storage.snapshot.date_last_modified = datetime.now()
        self.storage.snapshot.capture_completed_at = datetime.now(timezone.utc)

    def _rollback_failed_sync(self, journal: SnapshotTransactionJournal, previous_state: CapturedContentState, previous_modified: datetime | None, error: Exception) -> None:
        """Rollback data and only the acquisition fields changed by synchronization.

        Args:
            journal (SnapshotTransactionJournal): Transaction journal owning staged paths, persisted decisions and
                cleanup.
            previous_state (CapturedContentState): Prior captured-content state, preserving original manifest
                references and acquisition times.
            previous_modified (datetime | None): Previous sync date_last_modified; restored separately from capture
                fields.
            error (Exception): Original failure to propagate or preserve as the cause of a rollback failure.

        Returns:
            None: No return value.

        Raises:
            RuntimeError: Rollback failed, with the original synchronization error retained as the cause.
        """
        try:
            journal.decide_rollback(self.storage)
            snapshot = self.storage.snapshot
            previous_state.restore_associations(snapshot)
            snapshot.date_last_modified = previous_modified
            previous_state.restore_capture_interval(snapshot)
        except Exception:
            logger.exception("Snapshot synchronization rollback is incomplete; journal retained at '%s'.", journal.path)
            raise RuntimeError(f"Sync rollback is incomplete; journal retained at '{journal.path}'.") from error

    def _begin_sync_journal(self, replacements: list[SyncReplacement]) -> SnapshotTransactionJournal:
        """Persist the complete ordered swap plan before source capture begins.

        Args:
            replacements (list[SyncReplacement]): Complete ordered replacement plan, including target, staging and
                backup paths.

        Returns:
            SnapshotTransactionJournal: Prepared journal containing every sync replacement and staging root before
                acquisition begins.
        """
        entries: list[ReplacementEntry] = [
            {
                "folder_id": replacement.dir_assoc.folder_id,
                "stage": replacement.staging_dir.as_posix(),
                "destination": replacement.snapshot_copy_path.as_posix(),
                "backup": replacement.backup_dir.as_posix(),
                "had_original": replacement.had_original,
            }
            for replacement in replacements
        ]
        return SnapshotTransactionJournal.begin(
            self.storage.path_snapshot,
            "sync",
            {
                "entries": entries,
                "staging_roots": [entry["stage"] for entry in entries],
            },
        )
