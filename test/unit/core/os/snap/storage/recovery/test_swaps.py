"""Check conflict detection and resumable rollback across journal versions."""

from pathlib import Path

import pytest

from pylizlib.core.os.snap.storage.recovery import swaps
from pylizlib.core.os.snap.storage.recovery.models import ReplacementEntry
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal, TransactionRecoveryError, recover_pending_transactions


@pytest.fixture
def replacement_plan(tmp_path):
    scope = tmp_path.resolve() / "catalogue"
    scope.mkdir()
    entries: list[ReplacementEntry] = []
    for name in ("first", "second"):
        destination = scope.parent / name
        stage = scope.parent / f"{name}_staging_test"
        backup = scope.parent / f"{name}_bck_test"
        for path, contents in ((destination, "original"), (stage, "incoming")):
            path.mkdir()
            (path / "content").write_text(contents)
        entries.append({"folder_id": name, "destination": str(destination), "stage": str(stage), "backup": str(backup), "had_original": True})
    journal = SnapshotTransactionJournal.begin(scope, "restore_associations_manifest", {"entries": entries})
    return scope, journal, entries


def test_legacy_recovery_preserves_an_occupied_destination_and_backup(replacement_plan):
    scope, journal, entries = replacement_plan
    entry = entries[0]
    destination, backup = Path(entry["destination"]), Path(entry["backup"])
    destination.rename(backup)
    destination.mkdir()
    (destination / "foreign").write_text("new data")
    journal.payload["version"] = 1
    journal.payload["scope_root"] = scope.resolve().as_posix()
    journal.set_state("prepared")

    with pytest.raises(TransactionRecoveryError, match="cannot identify"):
        recover_pending_transactions(scope)

    assert (destination / "foreign").read_text() == "new data"
    assert (backup / "content").read_text() == "original"
    assert journal.path.is_file()


def test_rollback_restores_other_targets_before_reporting_a_conflict(replacement_plan):
    scope, journal, entries = replacement_plan
    swaps.publish_replacements(journal)
    first, second = (Path(entry["destination"]) for entry in entries)
    second_backup = Path(entries[1]["backup"])
    second.rename(scope.parent / "moved-incoming")
    second.mkdir()
    (second / "foreign").write_text("new data")

    with pytest.raises(TransactionRecoveryError, match="different entry occupies"):
        recover_pending_transactions(scope)

    assert (first / "content").read_text() == "original"
    assert (second / "foreign").read_text() == "new data"
    assert (second_backup / "content").read_text() == "original"
    second.rename(scope.parent / "saved-foreign")
    assert recover_pending_transactions(scope) == ["restore_associations_manifest"]
    assert recover_pending_transactions(scope) == []
    assert (first / "content").read_text() == (second / "content").read_text() == "original"
    assert (scope.parent / "saved-foreign" / "foreign").read_text() == "new data"


def test_rollback_rechecks_the_entry_it_parked(replacement_plan, monkeypatch):
    scope, journal, entries = replacement_plan
    swaps.publish_replacements(journal)
    destination = Path(entries[1]["destination"])
    stage = Path(entries[1]["stage"])
    backup = Path(entries[1]["backup"])
    rename = swaps.rename_and_sync

    def recreate_before_parking(source, target, **kwargs):
        if source == destination and target == stage:
            destination.rename(scope.parent / "moved-incoming")
            destination.mkdir()
            (destination / "foreign").write_text("new data")
        rename(source, target, **kwargs)

    monkeypatch.setattr(swaps, "rename_and_sync", recreate_before_parking)
    with pytest.raises(TransactionRecoveryError, match="changed while it was being moved"):
        recover_pending_transactions(scope)

    assert (destination / "foreign").read_text() == "new data"
    assert (backup / "content").read_text() == "original"
    assert journal.path.is_file()


def test_rollback_resumes_partial_staging_cleanup(replacement_plan, monkeypatch):
    scope, journal, entries = replacement_plan
    swaps.publish_replacements(journal)
    stage = Path(entries[0]["stage"])
    remove_entry = swaps.remove_entry

    def fail_during_cleanup(path):
        if path == stage:
            (stage / "content").unlink()
            raise PermissionError("cleanup interrupted")
        remove_entry(path)

    with monkeypatch.context() as m:
        m.setattr(swaps, "remove_entry", fail_during_cleanup)
        with pytest.raises(TransactionRecoveryError, match="cleanup interrupted"):
            recover_pending_transactions(scope)

    for entry in entries:
        assert (Path(entry["destination"]) / "content").read_text() == "original"
    assert recover_pending_transactions(scope) == ["restore_associations_manifest"]
    assert not stage.exists()
    assert not journal.path.exists()
