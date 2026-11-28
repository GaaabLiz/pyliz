"""Publish and recover a complete snapshot tree using its private staging paths."""

from pathlib import Path

from pylizlib.core.os.snap.domain import validate_directory_component
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.storage.recovery.models import ReplacementEntry
from pylizlib.core.os.snap.storage.recovery.swaps import ReplacementSwap, rollback_replacements
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal, TransactionRecoveryError


def _snapshot_replacement(journal: SnapshotTransactionJournal) -> ReplacementEntry:
    """Derive the only permitted paths for the journaled snapshot-tree swap.

    Args:
        journal (SnapshotTransactionJournal): Journal scoped to the catalogue root.

    Returns:
        ReplacementEntry: Replacement using only the validated snapshot ID and workspace.
    """
    data = journal.payload["payload"]
    scope_root = Path(journal.payload["scope_root"])
    snapshot_id = validate_directory_component(data.get("snapshot_id"), "transaction snapshot ID")
    if type(data.get("had_original")) is not bool:
        raise TransactionRecoveryError("Snapshot-tree journal 'had_original' must be a boolean.")
    entry: ReplacementEntry = {
        "folder_id": snapshot_id,
        "destination": str(scope_root / snapshot_id),
        "stage": str(journal.workspace / "snapshot"),
        "backup": str(journal.workspace / "original"),
        "had_original": data["had_original"],
    }
    if "publication" in data:
        entry["publication"] = data["publication"]
    return entry


def publish_snapshot_replacement(journal: SnapshotTransactionJournal) -> None:
    """Persist the complete tree's identity and decide publication before moving it.

    Args:
        journal (SnapshotTransactionJournal): Prepared journal owning the staged and original paths.

    Returns:
        None: After the snapshot tree has been published and committed.
    """
    entry = _snapshot_replacement(journal)
    entry["publication"] = ReplacementSwap(entry).record()
    journal.update_payload(publication=entry["publication"])
    report_phase(SnapshotOperationPhase.PUBLISHING)
    journal.set_state("commit_decided")
    ReplacementSwap(entry).publish()
    journal.set_state("committed")


def _recover_snapshot_tree(journal: SnapshotTransactionJournal, state: str) -> None:
    """Finish or undo a whole-snapshot publication using its private staging tree.

    Args:
        journal (SnapshotTransactionJournal): Live journal owning the workspace, durable state and cleanup.
        state (str): Known journal decision.

    Returns:
        None: After resolving the swap when it is safe to do so.

    Raises:
        TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
            is retained.
    """
    entry = _snapshot_replacement(journal)
    if state in {"prepared", "rollback_decided"}:
        rollback_replacements(journal, [entry])
    else:
        tracked = journal.payload.get("version") == 3
        ReplacementSwap(entry, tracked=tracked).complete(committed=state == "committed")
        if state == "commit_decided":
            journal.set_state("committed")
    journal.cleanup()
