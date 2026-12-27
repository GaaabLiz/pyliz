"""Scan pending journals and dispatch validated recovery to the matching handler."""

import json
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.entries import remove_entry as _remove_path
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_journal_check, report_phase
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.client_state import client_identity, local_restore_scope, local_transaction_scope
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import catalogue_access, is_active_journal, register_active_journal
from pylizlib.core.os.snap.storage.destinations import validate_backup_separation, validate_destructive_destinations
from pylizlib.core.os.snap.storage.journal.edits import _recover_edit
from pylizlib.core.os.snap.storage.journal.metadata import _refresh_snapshot_model
from pylizlib.core.os.snap.storage.journal.models import (
    JOURNAL_FILENAME,
    LOCAL_DESTINATION_OPERATIONS,
    PORTABLE_JOURNAL_VERSIONS,
    TRANSACTION_DIRECTORY,
    JournalCodec,
)
from pylizlib.core.os.snap.storage.journal.record import SnapshotTransactionJournal, TransactionRecoveryError, recovery_owner
from pylizlib.core.os.snap.storage.journal.removal import recover_association_removal
from pylizlib.core.os.snap.storage.journal.replacements import (
    recover_manifest_restore,
    recover_replacements,
)
from pylizlib.core.os.snap.storage.journal.swaps import _recover_snapshot_tree
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.tree import is_link_or_junction


class ForeignLocalTransactionError(TransactionRecoveryError):
    """A legacy shared journal requires recovery by its original client."""


class SnapshotRecoveryService:
    """Resolve pending journal records under the existing catalogue gate."""

    @classmethod
    def recover_pending_transactions(cls, scope_root: Path, storage=None, *, client_context=None) -> list[str]:
        """Recover every journal in one storage scope before new work begins.

        A ``prepared`` transaction rolls back; a ``commit_decided`` transaction
        finishes publishing its staged metadata; ``committed`` only needs cleanup.
        Journals owned by the current invocation are skipped. Journals that cannot
        be validated or recovered are left in place and raised so callers never
        proceed over an ambiguous tree. Competing owners fail at the catalogue gate
        before any workspace is scanned.

        Args:
            scope_root (Path): Storage scope whose pending journals are scanned; normalization follows the existing
                resolved-path policy.
            storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
                using snapshot metadata.
            client_context (tuple[Path, SnapshotSettings] | None): Catalogue and profile settings used to recover
                local-only journals when no shared SnapshotStorage is available.

        Returns:
            list[str]: Recovered operation names in workspace order; empty when no journal needed recovery. Recovery
                may rename/delete entries and refresh the live model.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
                is retained.
        """
        catalogue = storage.path_catalogue if storage is not None else client_context[0] if client_context is not None else scope_root
        with catalogue_access(catalogue, write=False):
            scope_root = Path(scope_root).resolve(strict=False)
            report_journal_check()
            transactions_path = scope_root / TRANSACTION_DIRECTORY
            if is_link_or_junction(transactions_path):
                raise TransactionRecoveryError(f"Transaction directory '{transactions_path}' cannot be a link.")
            if not transactions_path.exists():
                logger.debug("No pending snapshot transactions in scope=%s", scope_root)
                return []
            recovered = []

            # Visit journals deterministically; an ambiguous workspace blocks new operations.
            for workspace in sorted(transactions_path.iterdir()):
                if is_active_journal(workspace):
                    logger.debug("Skipping active snapshot transaction '%s' during metadata lookup.", workspace)
                    continue
                if is_link_or_junction(workspace) or not workspace.is_dir():
                    raise TransactionRecoveryError(f"Unexpected entry in transaction directory: '{workspace}'.")
                journal_path = workspace / JOURNAL_FILENAME

                # The process could stop after creating an empty workspace but before
                # publishing its journal. No destructive operation starts before it.
                if not journal_path.exists():
                    logger.debug("Removing unpublished empty snapshot transaction workspace=%s", workspace)
                    _remove_path(workspace)
                    continue

                # Validate the envelope before handing any destructive work to an operation handler.
                operation = "unknown"
                try:
                    payload = JournalCodec.decode(json.loads(SnapshotSerializer.read_text(journal_path)), scope_root)
                    operation = payload["operation"]
                    journal = SnapshotTransactionJournal(workspace, payload)
                    register_active_journal(workspace, catalogue=catalogue)
                    logger.info("Recovering snapshot operation=%s journal=%s state=%s", payload["operation"], workspace.name, payload["state"])
                    report_phase(SnapshotOperationPhase.RECOVERING, detail=payload["operation"])
                    cls.recover_one(journal, storage, client_context=client_context)
                    logger.info("Recovered snapshot operation=%s journal=%s", payload["operation"], workspace.name)
                except Exception as error:
                    logger.exception("Snapshot transaction recovery failed operation=%s journal=%s", operation, workspace)
                    if isinstance(error, TransactionRecoveryError):
                        raise
                    raise TransactionRecoveryError(f"Could not recover transaction '{workspace}': {error}") from error
                recovered.append(str(payload["operation"]))
            try:
                transactions_path.rmdir()

            # Another transaction may have started after the scan. Its own journal
            # remains authoritative; leaving the shared parent is harmless.
            except OSError:
                pass

            # Refresh the caller-owned model only after all selected recovery work completes.
            if recovered and storage is not None and storage.path_snapshot_json.is_file():
                _refresh_snapshot_model(storage)
            return recovered

    @classmethod
    def recover_storage_transactions(cls, storage) -> list[str]:
        """Recover catalogue-root and snapshot-root journals before a new operation.

        Args:
            storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
                using snapshot metadata.

        Returns:
            list[str]: Operation names recovered first from catalogue scope, then snapshot scope.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        with catalogue_access(storage.path_catalogue, write=False):
            recovered = cls.recover_pending_transactions(storage.path_catalogue, storage)
            recovered.extend(cls.recover_snapshot_transactions(storage))
            local_scope = local_transaction_scope(storage.path_catalogue, storage.settings, storage.snapshot.id)
            if local_scope is not None and local_scope.is_dir():
                recovered.extend(cls.recover_pending_transactions(local_scope, storage))
            return recovered

    @classmethod
    def recover_snapshot_transactions(cls, storage: SnapshotStorage) -> list[str]:
        """Recover one snapshot after its catalogue root has been checked under the same gate.

        Args:
            storage (SnapshotStorage): Selected snapshot and metadata adapter used to refresh the live model.

        Returns:
            list[str]: Recovered operation names in journal order, or an empty list if the snapshot directory is absent.
        """
        if not storage.path_snapshot.is_dir():
            return []
        return cls.recover_pending_transactions(storage.path_snapshot, storage)

    @staticmethod
    def recover_one(journal: SnapshotTransactionJournal, storage, *, client_context=None) -> None:
        """Dispatch one journal to rollback, commit completion or cleanup.

        Args:
            journal (SnapshotTransactionJournal): Live journal owning the workspace, durable state and cleanup.
            storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
                using snapshot metadata.
            client_context (tuple[Path, SnapshotSettings] | None): Catalogue and profile settings used to recover
                local-only journals when no shared SnapshotStorage is available.

        Returns:
            None: No return value; failure handling follows this operation's contract.

        Raises:
            TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
                is retained.
        """
        operation = journal.payload["operation"]
        if journal.payload.get("version") in PORTABLE_JOURNAL_VERSIONS and operation in LOCAL_DESTINATION_OPERATIONS and journal.payload.get("owner") != recovery_owner():
            raise ForeignLocalTransactionError(f"Interrupted '{operation}' affects local folders. Resume recovery on the computer that started it. Journal: '{journal.path}'.")

        if operation in {"install", "remove_associations"} and storage is not None:
            client = client_identity(storage.path_catalogue, storage.settings)
            if journal.payload.get("client_id") != client:
                raise ForeignLocalTransactionError(f"Interrupted '{operation}' belongs to another client profile or legacy registry. Resume with the original profile. Journal: '{journal.path}'.")

        state = journal.payload["state"]
        data = journal.payload["payload"]
        if operation == "snapshot_tree":
            _recover_snapshot_tree(journal, state)
            return
        if operation == "restore_associations_manifest":
            if journal.payload.get("client_id") is not None:
                if client_context is None:
                    raise ForeignLocalTransactionError("Local restore recovery requires its original catalogue and profile.")
                catalogue, settings = client_context
                if journal.payload["client_id"] != client_identity(catalogue, settings) or journal.scope_root != local_restore_scope(catalogue, settings):
                    raise ForeignLocalTransactionError("Local restore journal belongs to another profile.")
                targets = [(entry["folder_id"], entry["destination"]) for entry in data["entries"]]
                if any(not Path(path).is_absolute() for _, path in targets):
                    raise TransactionRecoveryError("Local restore contains a relative destination.")
                validate_destructive_destinations(targets, catalogue_path=catalogue, origin_os=None, operation="recover local restore", backup_path=settings.backup_path)
                validate_backup_separation((path for _, path in targets), settings.client_state_directory)
            registry = RetainedOriginalRegistry.for_catalogue(*client_context) if client_context is not None else RetainedOriginalRegistry(journal.scope_root)
            recover_manifest_restore(journal, state, data, retained_registry=registry)
            return
        if storage is None:
            raise TransactionRecoveryError(f"Transaction '{operation}' requires snapshot metadata context.")
        if operation == "remove_associations":
            recover_association_removal(journal, storage)
            return
        if operation == "edit":
            _recover_edit(journal, state, data, storage)
            return
        if operation not in {"install", "sync", "restore_associations"}:
            raise TransactionRecoveryError(f"Unknown snapshot transaction type: {operation!r}.")
        recover_replacements(journal, state, data, storage, operation)
