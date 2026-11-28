"""Exercise recovery across mount paths and computer ownership boundaries."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest

from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotSettings
from pylizlib.core.os.snap.storage.recovery import swaps
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal, TransactionRecoveryError, recover_pending_transactions


class InterruptedOperation(BaseException):
    """Simulate loss of the process without running ordinary exception rollback."""


@pytest.mark.parametrize("operation", ["create", "sync"])
def test_shared_journal_recovers_after_mount_path_changes(snapshot_workspace, monkeypatch, operation):
    """Complete a decided change through another mount path and device number."""
    original_root = snapshot_workspace / "first-mount"
    second_root = snapshot_workspace / "second-mount"
    catalogue = SnapshotCatalogue(original_root, SnapshotSettings())
    source = snapshot_workspace / "source"
    source.mkdir()
    file = source / "data.txt"
    file.write_text("original", encoding="utf-8")
    if operation == "sync":
        snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
        file.write_text("updated", encoding="utf-8")

    set_state = SnapshotTransactionJournal.set_state

    def interrupt_before_commit(journal, state):
        """Leave the durable commit decision for the next client to finish."""
        if state == "committed":
            raise InterruptedOperation
        set_state(journal, state)

    with patch.object(SnapshotTransactionJournal, "set_state", interrupt_before_commit), pytest.raises(InterruptedOperation):
        if operation == "sync":
            catalogue.sync_with_result(snapshot.id)
        else:
            catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])

    (journal_path,) = original_root.rglob("journal.json")
    saved = journal_path.read_text(encoding="utf-8")
    assert str(original_root) not in saved
    assert json.loads(saved)["state"] == "commit_decided"
    original_root.rename(second_root)

    identity = swaps._identity

    def identity_on_other_mount(path: Path):
        """Expose the same inode and timestamps under a different client device number."""
        current = identity(path)
        return None if current is None else [current[0] + 1, *current[1:]]

    monkeypatch.setattr(swaps, "_identity", identity_on_other_mount)
    reopened = SnapshotCatalogue(second_root, SnapshotSettings())
    (stored,) = reopened.get_overview().snapshots
    copy = second_root / stored.id / stored.directories[0].directory_name / file.name
    assert copy.read_text(encoding="utf-8") == file.read_text(encoding="utf-8")
    assert not list(second_root.rglob("journal.json"))


def test_foreign_computer_does_not_recover_a_local_destination(snapshot_workspace, monkeypatch):
    """Keep the interrupted journal and the staged local copy for their original computer."""
    root = snapshot_workspace / "catalogue"
    root.mkdir()
    target = snapshot_workspace / "destination"
    stage = target.with_name(f"{target.name}_staging_example")
    stage.mkdir()
    captured = stage / "data.txt"
    captured.write_text("capture", encoding="utf-8")
    owner = "a" * 64
    monkeypatch.setattr("pylizlib.core.os.snap.storage.transactions.recovery_owner", lambda: owner)
    journal = SnapshotTransactionJournal.begin(
        root,
        "restore_associations_manifest",
        {
            "entries": [
                {
                    "folder_id": "association",
                    "stage": str(stage),
                    "destination": str(target),
                    "backup": str(target.with_name(f"{target.name}_bck_example")),
                    "had_original": False,
                }
            ],
        },
    )
    monkeypatch.setattr("pylizlib.core.os.snap.storage.recovery.coordinator.recovery_owner", lambda: "b" * 64)
    with pytest.raises(TransactionRecoveryError, match="computer that started it"):
        recover_pending_transactions(root)
    assert captured.read_text(encoding="utf-8") == "capture"
    assert journal.path.is_file()

    monkeypatch.setattr("pylizlib.core.os.snap.storage.recovery.coordinator.recovery_owner", lambda: owner)
    assert recover_pending_transactions(root) == ["restore_associations_manifest"]
    assert not journal.path.exists()
    assert not stage.exists()
