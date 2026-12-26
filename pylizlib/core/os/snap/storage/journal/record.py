"""Persist journal decisions and identify the owner of local-folder operations."""

import ctypes
import hashlib
import shutil
import sys
import uuid
from functools import cache
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.durability import sync_directory as _sync_directory
from pylizlib.core.os.filesystem.entries import remove_entry as _remove_path
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.coordination import register_active_journal
from pylizlib.core.os.snap.storage.journal.models import (
    JOURNAL_FILENAME,
    LOCAL_DESTINATION_OPERATIONS,
    PORTABLE_JOURNAL_OPERATIONS,
    PORTABLE_JOURNAL_VERSION,
    PORTABLE_JOURNAL_VERSIONS,
    TRACKED_REPLACEMENT_OPERATIONS,
    TRANSACTION_DIRECTORY,
    VALID_STATES,
    JournalCodec,
)
from pylizlib.core.os.snap.storage.tree import is_link_or_junction

_VALID_STATES = VALID_STATES


class TransactionRecoveryError(RuntimeError):
    """A transaction journal is invalid or its recovery could not complete safely."""


class SnapshotTransactionJournal:
    """Persist a transaction decision before its old copies may be removed.

    Attributes:
        workspace (Path): Private transaction directory owning staged metadata and relative edit entries.
        path (Path): Native filesystem entry operated on by this method.
        payload (dict): Journal envelope or operation fields retained without schema coercion; None starts with an
            empty payload.
    """

    def __init__(self, workspace: Path, payload: dict):
        """Bind an existing transaction workspace and its in-memory journal data.

        Args:
            workspace (Path): Private transaction workspace containing staged metadata and relative edit names.
            payload (dict): Persisted envelope retained by reference, including operation data and unknown fields.

        Returns:
            None: No return value; failure handling follows this operation's contract.

        Notes:
            payload is retained by reference. Binding an existing workspace does not itself validate the envelope or
            write a journal; recovery performs validation before destructive replay.
        """
        self.workspace = Path(workspace)
        self.path = self.workspace / JOURNAL_FILENAME
        self.payload = payload

    @classmethod
    def begin(cls, scope_root: Path, operation: str, payload: dict | None = None, *, client_id: str | None = None, catalogue: Path | None = None):
        """Create and atomically publish a prepared journal in ``scope_root``.

        Args:
            scope_root (Path): Storage scope whose pending journals are scanned; normalization follows the existing
                resolved-path policy.
            operation (str): Operation discriminator; determines which path and recovery policy applies.
            client_id (str | None): Owner profile of a local installation or removal.
            catalogue (Path | None): Exact catalogue scope owning the workspace, when recovery has a wider scope.
            payload (dict | None): Persisted envelope retained by reference, including operation data and unknown
                fields.

        Returns:
            SnapshotTransactionJournal: Prepared journal after its first atomic write; no destination has been
                modified.

        Raises:
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.

        Notes:
            A non-empty payload dictionary is retained by reference; None or an empty dictionary uses a new empty
            mapping, matching the existing truthiness rule. Version 5 binds local-folder recovery to its
            initiating computer and locates shared data relative to the catalogue.
        """
        scope_root = Path(scope_root).resolve(strict=False)
        if not scope_root.is_dir() or is_link_or_junction(scope_root):
            raise ValueError(f"Transaction scope '{scope_root}' must be a real directory.")
        portable = operation in PORTABLE_JOURNAL_OPERATIONS
        data = {
            "version": PORTABLE_JOURNAL_VERSION if portable else 1,
            "scope_root": JournalCodec.scope_name(scope_root, operation) if portable else scope_root.as_posix(),
            "operation": operation,
            "state": "prepared",
            "payload": payload or {},
        }
        if operation in LOCAL_DESTINATION_OPERATIONS:
            data["owner"] = recovery_owner()
            if client_id is not None:
                data["client_id"] = client_id
        if operation == "edit":
            data["payload"].setdefault("rollback_phase", "not_started")

        transactions_path = scope_root / TRANSACTION_DIRECTORY
        if is_link_or_junction(transactions_path):
            raise ValueError(f"Transaction directory '{transactions_path}' cannot be a link.")
        transactions_path.mkdir(exist_ok=True)
        if not _sync_directory(scope_root):
            logger.warning(f"Directory-entry durability is unavailable for transaction scope '{scope_root}'.")
        workspace = transactions_path / uuid.uuid4().hex
        workspace.mkdir()
        register_active_journal(workspace, catalogue=catalogue)
        journal = cls(workspace, data)
        try:
            if not _sync_directory(transactions_path):
                logger.warning(f"Directory-entry durability is unavailable for transaction directory '{transactions_path}'.")
            journal._write()
        except Exception:
            logger.exception("Could not prepare snapshot transaction operation=%s scope=%s", operation, scope_root)
            shutil.rmtree(workspace, ignore_errors=True)
            try:
                transactions_path.rmdir()
            except OSError:
                pass
            raise
        logger.info("Prepared snapshot transaction operation=%s journal=%s scope=%s", operation, workspace.name, scope_root)
        return journal

    @property
    def scope_root(self) -> Path:
        """Locate the scope from the private workspace on the current mount.

        Returns:
            Path: Scope directory containing the transaction directory.
        """
        return self.workspace.parent.parent

    @property
    def tracks_publication(self) -> bool:
        """Check whether recovery is required to prove the identity of each swap.

        Returns:
            bool: True for tracked replacement operations in v3 and later.
        """
        return self.payload.get("version") in {3, *PORTABLE_JOURNAL_VERSIONS} and self.payload.get("operation") in TRACKED_REPLACEMENT_OPERATIONS

    @property
    def tracks_content(self) -> bool:
        """Check whether replacement recovery must verify staged file contents.

        Returns:
            bool: True for v5 tracked replacement operations.
        """
        return self.payload.get("version") == PORTABLE_JOURNAL_VERSION and self.payload.get("operation") in TRACKED_REPLACEMENT_OPERATIONS

    @property
    def portable_swap(self) -> bool:
        """Check whether the swap is entirely within one shared catalogue scope.

        Returns:
            bool: True for portable snapshot and sync swaps, whose paths may be observed on different mounts.
        """
        return self.payload.get("version") in PORTABLE_JOURNAL_VERSIONS and self.payload.get("operation") in {"snapshot_tree", "sync"}

    def set_state(self, state: str) -> None:
        """Atomically persist the next recovery decision.

        Args:
            state (str): Known recovery decision name; no additional transition graph is imposed.

        Returns:
            None: No return value; failure handling follows this operation's contract.

        Raises:
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.

        Notes:
            The in-memory state changes before writing. If persistence fails, that live field still contains the
            proposed state. Known state names are validated without imposing additional transition restrictions.
        """
        if state not in _VALID_STATES:
            raise ValueError(f"Unknown transaction state: {state!r}.")
        self.payload["state"] = state
        self._write()
        logger.debug("Snapshot transaction operation=%s journal=%s state=%s", self.payload.get("operation"), self.workspace.name, state)

    def finalize(self, cleanup_paths=(), operation: str = "Snapshot operation") -> bool:
        """Remove committed staging and keep the journal if any removal fails.

        Args:
            cleanup_paths (Iterable[Path]): Committed backup/staging paths to remove before deleting the journal.
                Original directories displaced by install and restore operations are retained for manual review and
                deletion because applications may still write through handles opened before publication.
            operation (str): Operation discriminator; determines which path and recovery policy applies.

        Returns:
            bool: True when cleanup completes; False when a cleanup error is logged and the journal is retained.

        Notes:
            Cleanup is best effort and may already have removed part of a backup before failure. Never use cleanup
            leftovers as an unconditional rollback source after commit.

            False can mean cleanup partially succeeded before failing. A missing subset of backup entries must not
            trigger a new rollback after the content commit.
        """
        report_phase(SnapshotOperationPhase.FINALIZING)
        failed = False
        retained = set(self._retained_original_paths())
        for path in cleanup_paths:
            path = Path(path)
            if path in retained:
                logger.info("Retained original directory for manual review and deletion path=%s", path)
                continue
            try:
                _remove_path(path)
            except OSError as error:
                failed = True
                logger.warning(f"{operation} committed, but could not remove '{path}': {error}")
        if failed:
            return False
        try:
            self.cleanup()
        except OSError as error:
            logger.warning(f"{operation} committed, but journal cleanup failed at '{self.workspace}': {error}")
            return False
        try:
            self.workspace.parent.rmdir()
        except OSError:
            pass
        logger.debug("Finalized snapshot transaction operation=%s journal=%s", self.payload.get("operation"), self.workspace.name)
        return True

    def _retained_original_paths(self) -> tuple[Path, ...]:
        """List external originals that must outlive the publication journal.

        Returns:
            tuple[Path, ...]: Displaced install and restore targets retained at their generated backup paths.
        """
        if self.payload.get("operation") not in {"install", "restore_associations", "restore_associations_manifest"}:
            return ()
        data = self.payload.get("payload")
        entries = data.get("entries", []) if isinstance(data, dict) else []
        return tuple(Path(entry["backup"]) for entry in entries if isinstance(entry, dict) and entry.get("had_original") is True and isinstance(entry.get("backup"), str))

    def update_payload(self, **values) -> None:
        """Persist additional staged paths or plan entries before publication.

        Args:
            **values (object): Payload fields to merge in place and persist without changing unrelated fields.

        Returns:
            None: No return value; failure handling follows this operation's contract.
        """
        self.payload["payload"].update(values)
        self._write()
        logger.debug("Updated snapshot transaction operation=%s journal=%s fields=%s", self.payload.get("operation"), self.workspace.name, sorted(values))

    def cleanup(self) -> None:
        """Remove a resolved transaction workspace and its journal sidecars.

        Returns:
            None: No return value; failure handling follows this operation's contract.
        """
        _remove_path(self.workspace)
        try:
            self.workspace.parent.rmdir()
        except OSError:
            pass

    def recover(self, storage=None, *, client_context=None) -> None:
        """Run the same idempotent recovery used after a process restart.

        Args:
            storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
                using snapshot metadata.
            client_context (tuple[Path, SnapshotSettings] | None): Catalogue and profile settings for local-only recovery.

        Returns:
            None: No return value; failure handling follows this operation's contract.
        """
        from pylizlib.core.os.snap.storage.journal.recovery import SnapshotRecoveryService

        SnapshotRecoveryService.recover_one(self, storage, client_context=client_context)

    def decide_rollback(self, storage=None, *, client_context=None) -> None:
        """Persist rollback intent before restoring entries and removing staging.

        Args:
            storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
                using snapshot metadata.
            client_context (tuple[Path, SnapshotSettings] | None): Catalogue and profile settings for local-only recovery.

        Returns:
            None: No return value; failure handling follows this operation's contract.
        """
        report_phase(SnapshotOperationPhase.ROLLING_BACK)
        self.set_state("rollback_decided")
        self.recover(storage, client_context=client_context)

    def _write(self) -> None:
        """Encode and atomically replace this journal file.

        Returns:
            None: No return value; failure handling follows this operation's contract.
        """
        try:
            SnapshotSerializer.write_text(self.path, JournalCodec.encode(self.payload, self.scope_root))
        except Exception:
            logger.exception("Could not persist snapshot transaction operation=%s journal=%s", self.payload.get("operation"), self.path)
            raise


def _macos_host_id() -> str:
    """Read the hardware UUID without reporting the raw identifier.

    Returns:
        str: Hexadecimal host UUID.

    Raises:
        OSError: The platform could not read its hardware UUID.
    """
    gethostuuid = ctypes.CDLL(None, use_errno=True).gethostuuid
    gethostuuid.argtypes = (ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(ctypes.c_long))
    gethostuuid.restype = ctypes.c_int
    identifier = (ctypes.c_ubyte * 16)()
    timeout = (ctypes.c_long * 2)(2, 0)
    if gethostuuid(identifier, timeout) != 0 or not any(identifier):
        raise OSError("Cannot determine the identity of this Mac for local-folder recovery.")
    return bytes(identifier).hex()


@cache
def recovery_owner() -> str:
    """Derive a stable per-computer token without storing raw system identifiers.

    Returns:
        str: Namespaced hash of the machine identifier.

    Raises:
        OSError: No stable host identity could be read on this computer.
    """
    if sys.platform == "win32":
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            identifier, _ = winreg.QueryValueEx(key, "MachineGuid")
    elif sys.platform == "darwin":
        identifier = _macos_host_id()
    else:
        identifier = Path("/etc/machine-id").read_text(encoding="ascii")
    if not isinstance(identifier, str) or not identifier.strip():
        raise OSError("Cannot determine the computer identity for local-folder recovery.")
    return hashlib.sha256(f"pyliz-recovery/{sys.platform}/{identifier.strip().lower()}".encode()).hexdigest()
