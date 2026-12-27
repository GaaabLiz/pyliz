"""Historical imports for snapshot transaction persistence and recovery."""

from pathlib import Path

from pylizlib.core.os.filesystem.durability import rename_and_sync as rename_and_sync
from pylizlib.core.os.snap.storage.journal.models import TRANSACTION_DIRECTORY as TRANSACTION_DIRECTORY
from pylizlib.core.os.snap.storage.journal.models import MetadataPaths
from pylizlib.core.os.snap.storage.journal.record import SnapshotTransactionJournal as SnapshotTransactionJournal
from pylizlib.core.os.snap.storage.journal.record import TransactionRecoveryError as TransactionRecoveryError


def recover_pending_transactions(scope_root: Path, storage=None) -> list[str]:
    """Compatibility entry point; see SnapshotRecoveryService.recover_pending_transactions for its contract.

    Args:
        scope_root (Path): Storage scope whose pending journals are scanned; normalization follows the existing
            resolved-path policy.
        storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
            using snapshot metadata.

    Returns:
        list[str]: Recovered operation names in workspace order; empty when no journal needed recovery. Recovery
            may rename/delete entries and refresh the live model.
    """
    from pylizlib.core.os.snap.storage.journal.recovery import SnapshotRecoveryService

    return SnapshotRecoveryService.recover_pending_transactions(scope_root, storage)


def recover_storage_transactions(storage) -> list[str]:
    """Compatibility entry point; see SnapshotRecoveryService.recover_storage_transactions for its contract.

    Args:
        storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
            using snapshot metadata.

    Returns:
        list[str]: Operation names recovered first from catalogue scope, then snapshot scope.
    """
    from pylizlib.core.os.snap.storage.journal.recovery import SnapshotRecoveryService

    return SnapshotRecoveryService.recover_storage_transactions(storage)


def prepare_snapshot_metadata(storage, workspace: Path, *, field_name: str | None = None, field_value=None) -> MetadataPaths:
    """Compatibility entry point; see journal.metadata.prepare_snapshot_metadata for its contract.

    Args:
        storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
            using snapshot metadata.
        workspace (Path): Private transaction workspace containing staged metadata and relative edit names.
        field_name (str | None): Single metadata field to patch, or None to serialize the complete live model.
        field_value (object): Value for the requested partial metadata update; ignored for a complete model save.

    Returns:
        MetadataPaths: Workspace-relative old/new filenames and the active metadata basename under keys old, new and
            target.
    """
    from pylizlib.core.os.snap.storage.journal.metadata import prepare_snapshot_metadata as implementation

    return implementation(storage, workspace, field_name=field_name, field_value=field_value)
