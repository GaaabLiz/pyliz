"""Exercise each recovery decision through the compatibility entry point."""

import os

import pytest

from pylizlib.core.os.snap.storage.journal.swaps import ReplacementSwap, publish_replacements
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal, TransactionRecoveryError, recover_pending_transactions


@pytest.mark.parametrize("state", ["prepared", "rollback_decided", "commit_decided", "committed"])
def test_snapshot_tree_recovery_is_repeatable(tmp_path, state, caplog):
    """A full-tree journal rolls back or commits according to its durable decision."""
    scope = tmp_path / "catalogue"
    scope.mkdir()
    journal = SnapshotTransactionJournal.begin(scope, "snapshot_tree", {"snapshot_id": "snapshot", "had_original": False})
    stage = journal.workspace / "snapshot"
    stage.mkdir()
    (stage / "content").write_text("new")
    destination = scope / "snapshot"
    entry = {
        "folder_id": "snapshot",
        "stage": str(stage),
        "destination": str(destination),
        "backup": str(journal.workspace / "original"),
        "had_original": False,
    }
    journal.update_payload(publication=ReplacementSwap(entry).record())
    if state == "committed":
        stage.rename(destination)
    journal.set_state(state)

    with caplog.at_level("INFO", logger="PylizLib"):
        assert recover_pending_transactions(scope) == ["snapshot_tree"]
        assert recover_pending_transactions(scope) == []

    assert destination.exists() is (state in {"commit_decided", "committed"})
    if destination.exists():
        assert (destination / "content").read_text() == "new"
    assert not journal.workspace.exists()
    assert caplog.text.count("Recovering snapshot operation=snapshot_tree") == 1
    assert caplog.text.count("Recovered snapshot operation=snapshot_tree") == 1


@pytest.mark.parametrize("state", ["prepared", "rollback_decided", "commit_decided", "committed"])
def test_standalone_manifest_restore_preserves_the_decided_version(tmp_path, state):
    """AD recovery outside the catalogue requires no snapshot metadata context."""
    scope = tmp_path / "catalogue"
    scope.mkdir()
    target = tmp_path / "live"
    stage = tmp_path / "live_staging_test"
    backup = tmp_path / "live_bck_test"
    target.mkdir()
    stage.mkdir()
    (target / "content").write_text("old")
    (stage / "content").write_text("new")
    entry = {"folder_id": "stable", "stage": str(stage), "destination": str(target), "backup": str(backup), "had_original": True}
    entry["publication"] = ReplacementSwap(entry).record()
    journal = SnapshotTransactionJournal.begin(scope, "restore_associations_manifest", {"entries": [entry]})
    if state != "commit_decided":
        target.rename(backup)
        stage.rename(target)
    journal.set_state(state)

    assert recover_pending_transactions(scope) == ["restore_associations_manifest"]
    assert recover_pending_transactions(scope) == []
    expected = "new" if state in {"commit_decided", "committed"} else "old"
    assert (target / "content").read_text() == expected
    assert not stage.exists()
    assert backup.exists()
    expected_backup = "old" if state in {"commit_decided", "committed"} else "new"
    assert (backup / "content").read_text() == expected_backup


@pytest.mark.skipif(os.name == "nt", reason="Windows sharing flags prevent this open-handle race.")
def test_restore_recovery_keeps_original_after_late_save_in_final_cleanup(tmp_path, monkeypatch):
    """A save after final verification remains reachable through the retained backup."""
    scope = tmp_path / "catalogue"
    scope.mkdir()
    target = tmp_path / "live"
    stage = tmp_path / "live_staging_test"
    backup = tmp_path / "live_bck_test"
    target.mkdir()
    stage.mkdir()
    original = target / "content"
    original.write_text("old")
    (stage / "content").write_text("new")
    entry = {"folder_id": "stable", "stage": str(stage), "destination": str(target), "backup": str(backup), "had_original": True}
    entry["publication"] = ReplacementSwap(entry).record()
    journal = SnapshotTransactionJournal.begin(scope, "restore_associations_manifest", {"entries": [entry]})
    with original.open("r+b") as editor:
        publish_replacements(journal)
        journal.set_state("commit_decided")
        cleanup = SnapshotTransactionJournal.cleanup

        def save_before_workspace_cleanup(self):
            if self.workspace == journal.workspace:
                editor.seek(0)
                editor.write(b"late save")
                editor.truncate()
                editor.flush()
            cleanup(self)

        monkeypatch.setattr(SnapshotTransactionJournal, "cleanup", save_before_workspace_cleanup)
        assert recover_pending_transactions(scope) == ["restore_associations_manifest"]

    assert (target / "content").read_text() == "new"
    assert (backup / "content").read_text() == "late save"
    assert not journal.workspace.exists()


def test_install_finalization_retains_original_and_removes_staging(tmp_path):
    """Normal finalization keeps external originals available for manual review."""
    scope = tmp_path / "catalogue"
    scope.mkdir()
    target = tmp_path / "live"
    stage = tmp_path / "live_staging_test"
    backup = tmp_path / "live_bck_test"
    target.mkdir()
    stage.mkdir()
    backup.mkdir()
    (backup / "content").write_text("old")
    (stage / "content").write_text("new")
    entry = {"folder_id": "stable", "stage": str(stage), "destination": str(target), "backup": str(backup), "had_original": True}
    journal = SnapshotTransactionJournal.begin(scope, "install", {"entries": [entry]})
    journal.set_state("committed")

    assert journal.finalize([backup, stage], "Installation")

    assert (backup / "content").read_text() == "old"
    assert not stage.exists()
    assert not journal.workspace.exists()


def test_journal_logs_only_persisted_decisions(tmp_path, monkeypatch, caplog):
    """A failed decision write must not emit a successful persistence message."""
    journal = SnapshotTransactionJournal(tmp_path, {"state": "prepared"})

    def failed_write():
        """Simulate a failed durable decision without changing the visible outcome."""
        raise OSError("journal persistence failed")

    monkeypatch.setattr(journal, "_write", failed_write)
    with caplog.at_level("DEBUG", logger="PylizLib"):
        with pytest.raises(OSError, match="persistence failed"):
            journal.set_state("committed")
    assert "decision=committed" not in caplog.text


@pytest.mark.parametrize("has_storage", [False, True])
def test_dispatch_checks_metadata_context_before_unknown_operation(tmp_path, has_storage):
    """The legacy first failure differs depending on whether metadata context exists."""
    journal = SnapshotTransactionJournal(tmp_path, {"operation": "unknown", "state": "prepared", "payload": {}})
    expected = "Unknown snapshot transaction type" if has_storage else "requires snapshot metadata context"
    with pytest.raises(TransactionRecoveryError, match=expected):
        journal.recover(object() if has_storage else None)


def test_standalone_restore_rejects_unknown_state_before_cleanup(tmp_path):
    """Direct journal replay still rejects a state not handled by the AD handler."""
    journal = SnapshotTransactionJournal(tmp_path, {"operation": "restore_associations_manifest", "state": "unknown", "payload": {"entries": []}})
    with pytest.raises(TransactionRecoveryError, match="unsupported state"):
        journal.recover()
    assert tmp_path.is_dir()
