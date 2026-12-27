"""Check conflict detection and resumable rollback across journal versions."""

import os
from pathlib import Path

import pytest

from pylizlib.core.os.snap.storage.journal import swaps
from pylizlib.core.os.snap.storage.journal.models import ReplacementEntry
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


def test_recovery_preserves_modified_published_tree_and_original_backup(replacement_plan):
    scope, journal, entries = replacement_plan
    swaps.publish_replacements(journal)
    destination = Path(entries[0]["destination"])
    backup = Path(entries[0]["backup"])
    (destination / "content").write_text("modified after publication")

    with pytest.raises(TransactionRecoveryError, match="published content changed"):
        recover_pending_transactions(scope)

    assert (destination / "content").read_text() == "modified after publication"
    assert (backup / "content").read_text() == "original"
    assert journal.path.is_file()


def test_rollback_preserves_write_seen_during_published_tree_fingerprint(replacement_plan, monkeypatch):
    scope, journal, entries = replacement_plan
    entry = entries[0]
    destination = Path(entry["destination"])
    stage = Path(entry["stage"])
    (stage / "nested").mkdir()
    (stage / "nested" / "second").write_bytes(b"later")
    swaps.publish_replacements(journal)
    changed = False
    fingerprint_tree = swaps.fingerprint_tree

    def fingerprint_with_concurrent_write(path, **kwargs):
        nonlocal changed
        if path == destination:
            first = path / "content"

            def mutate_after_first_file(total: int) -> None:
                nonlocal changed
                if total > len(b"incoming") and not changed:
                    first.write_text("user edit during recovery", encoding="utf-8")
                    changed = True

            return fingerprint_tree(path, progress_callback=mutate_after_first_file)
        return fingerprint_tree(path, **kwargs)

    monkeypatch.setattr(swaps, "fingerprint_tree", fingerprint_with_concurrent_write)
    with pytest.raises(TransactionRecoveryError, match="changed while fingerprinting"):
        recover_pending_transactions(scope)

    assert changed
    assert (destination / "content").read_text(encoding="utf-8") == "user edit during recovery"
    assert (Path(entry["backup"]) / "content").read_text(encoding="utf-8") == "original"
    assert journal.path.is_file()


@pytest.mark.parametrize("entry_type", ["file", "directory"])
def test_rollback_detects_same_inode_content_change(tmp_path, entry_type):
    destination = tmp_path / "destination"
    stage = tmp_path / "stage"
    backup = tmp_path / "backup"
    if entry_type == "directory":
        destination.mkdir()
        stage.mkdir()
        (destination / "content").write_text("original")
        (stage / "content").write_text("incoming")
    else:
        destination.write_text("original")
        stage.write_text("incoming")
    entry: ReplacementEntry = {
        "folder_id": "test",
        "destination": str(destination),
        "stage": str(stage),
        "backup": str(backup),
        "had_original": True,
    }
    swap = swaps.ReplacementSwap(entry)
    entry["publication"] = swap.record()
    swap = swaps.ReplacementSwap(entry, content_tracked=True)
    swap.publish()
    published_path = destination / "content" if entry_type == "directory" else destination
    published_stat = published_path.stat()
    published_path.write_text("user modification")
    if entry_type == "file":
        os.utime(published_path, ns=(published_stat.st_atime_ns, published_stat.st_mtime_ns))

    with pytest.raises(TransactionRecoveryError, match="published content changed"):
        swap.rollback()

    assert published_path.read_text() == "user modification"
    original_path = backup / "content" if entry_type == "directory" else backup
    assert original_path.read_text() == "original"


@pytest.mark.parametrize("timing", ["before_move", "after_move"])
def test_rollback_preserves_content_changed_while_parking_tree(replacement_plan, monkeypatch, timing):
    scope, journal, entries = replacement_plan
    swaps.publish_replacements(journal)
    entry = entries[0]
    destination = Path(entry["destination"])
    stage = Path(entry["stage"])
    backup = Path(entry["backup"])
    destination_file = destination / "content"
    staged_identity = destination_file.stat()
    rename = swaps.rename_and_sync

    def interleave_write(source, target, **kwargs):
        if source == destination and target == stage:
            if timing == "before_move":
                destination_file.write_text("changed during rollback")
            rename(source, target, **kwargs)
            if timing == "after_move":
                (stage / "content").write_text("changed during rollback")
            return
        rename(source, target, **kwargs)

    monkeypatch.setattr(swaps, "rename_and_sync", interleave_write)
    with pytest.raises(TransactionRecoveryError, match="changed while it was being parked"):
        recover_pending_transactions(scope)

    staged_file = stage / "content"
    assert os.path.samestat(staged_identity, staged_file.stat())
    assert staged_file.read_text() == "changed during rollback"
    assert (backup / "content").read_text() == "original"
    assert journal.path.is_file()


def test_rollback_retry_preserves_content_changed_in_already_parked_stage(replacement_plan):
    scope, journal, entries = replacement_plan
    swaps.publish_replacements(journal)
    entry = entries[0]
    destination = Path(entry["destination"])
    stage = Path(entry["stage"])
    backup = Path(entry["backup"])

    journal.set_state("rollback_decided")
    swaps.rename_and_sync(destination, stage, exclusive=True)
    (stage / "content").write_text("changed between recovery attempts")

    with pytest.raises(TransactionRecoveryError, match="staged content changed before rollback resumed"):
        recover_pending_transactions(scope)

    assert (stage / "content").read_text() == "changed between recovery attempts"
    assert (backup / "content").read_text() == "original"
    assert not destination.exists()
    assert journal.path.is_file()


def test_legacy_rollback_refuses_to_delete_unverifiable_parked_stage(replacement_plan):
    scope, journal, entries = replacement_plan
    swaps.publish_replacements(journal)
    entry = entries[0]
    destination = Path(entry["destination"])
    stage = Path(entry["stage"])
    backup = Path(entry["backup"])
    entry["publication"].pop("staged_digest")
    entry["publication"].pop("original_digest")
    journal.payload["version"] = 4
    journal.set_state("rollback_decided")
    swaps.rename_and_sync(destination, stage, exclusive=True)
    (stage / "content").write_text("legacy stage edit")
    journal.update_payload(entries=entries)

    with pytest.raises(TransactionRecoveryError, match="cannot be verified"):
        recover_pending_transactions(scope)

    assert (stage / "content").read_text() == "legacy stage edit"
    assert (backup / "content").read_text() == "original"
    assert journal.path.is_file()


@pytest.mark.skipif(os.name == "nt", reason="Windows sharing flags prevent this open-handle race.")
@pytest.mark.parametrize("state", ["commit_decided", "committed"])
def test_committed_recovery_preserves_late_writes_to_original_backup(replacement_plan, state):
    scope, journal, entries = replacement_plan
    entry = entries[0]
    destination = Path(entry["destination"])
    backup = Path(entry["backup"])
    original = destination / "content"
    with original.open("r+b") as editor:
        swaps.publish_replacements(journal)
        editor.seek(0)
        editor.write(b"late save")
        editor.truncate()
        editor.flush()
        journal.set_state("commit_decided")
        if state == "committed":
            journal.set_state("committed")

        with pytest.raises(TransactionRecoveryError, match="original backup content changed"):
            recover_pending_transactions(scope)

    assert (destination / "content").read_text() == "incoming"
    assert (backup / "content").read_text() == "late save"
    assert journal.path.is_file()


@pytest.mark.skipif(os.name == "nt", reason="Windows sharing flags prevent this open-handle race.")
def test_rollback_cleanup_retry_preserves_late_write_in_published_copy(replacement_plan, monkeypatch):
    scope, journal, entries = replacement_plan
    swaps.publish_replacements(journal)
    destination = Path(entries[0]["destination"])
    backup = Path(entries[0]["backup"])
    stage = Path(entries[0]["stage"])
    published_file = destination / "content"
    journal.set_state("rollback_decided")
    cleanup = SnapshotTransactionJournal.cleanup

    def interrupt_journal_cleanup(transaction):
        if transaction.workspace == journal.workspace:
            raise PermissionError("cleanup interrupted")
        cleanup(transaction)

    with published_file.open("r+b") as editor:
        with monkeypatch.context() as patch:
            patch.setattr(SnapshotTransactionJournal, "cleanup", interrupt_journal_cleanup)
            with pytest.raises(TransactionRecoveryError, match="cleanup interrupted"):
                recover_pending_transactions(scope)

        for entry in entries:
            assert (Path(entry["destination"]) / "content").read_text() == "original"
            assert not Path(entry["stage"]).exists()
            assert (Path(entry["backup"]) / "content").read_text() == "incoming"

        editor.seek(0)
        editor.write(b"late save")
        editor.truncate()
        editor.flush()

    assert journal.path.is_file()
    assert recover_pending_transactions(scope) == ["restore_associations_manifest"]
    assert not stage.exists()
    assert not journal.path.exists()
    assert (destination / "content").read_text() == "original"
    assert (backup / "content").read_text() == "late save"
    from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry

    assert set(RetainedOriginalRegistry(scope).active_paths()) == {Path(entry["backup"]) for entry in entries}
