"""Tests for identity-checked retained-original records."""

import pytest

from pylizlib.core.os.snap.domain import SnapshotSettings
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry


def test_registry_tracks_exact_retained_paths_and_rejects_reused_names(tmp_path):
    """A new user entry at a previously retained path must stay in source scans."""
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "settings.txt"
    original.write_text("new content", encoding="utf-8")
    retained = source / "settings.txt_bck_ABC123"
    retained.write_text("old content", encoding="utf-8")

    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction(
        "snapshot-1",
        "transaction-1",
        "install",
        [{"destination": str(original), "backup": str(retained), "had_original": True}],
    )

    assert registry.paths_below((source,)) == (retained,)
    assert registry.active_paths() == (retained,)

    moved = source / "previous-copy"
    retained.rename(moved)
    retained.write_text("user-created data", encoding="utf-8")

    assert registry.paths_below((source,)) == ()
    assert moved.read_text(encoding="utf-8") == "old content"
    assert retained.read_text(encoding="utf-8") == "user-created data"


@pytest.mark.parametrize("entry_type", ["file", "directory"])
def test_delete_removes_only_the_selected_retained_entry(tmp_path, entry_type):
    """Manual deletion handles files and directories after checking recorded identity."""
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "config"
    retained = source / "config_bck_ABC123"
    if entry_type == "directory":
        original.mkdir()
        retained.mkdir()
        (retained / "old.txt").write_text("old", encoding="utf-8")
    else:
        original.write_text("new", encoding="utf-8")
        retained.write_text("old", encoding="utf-8")
    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction(
        "snapshot-1",
        "transaction-1",
        "install",
        [{"destination": str(original), "backup": str(retained), "had_original": True}],
    )
    [record] = registry.active_records()

    registry.delete(record.record_id)

    assert not retained.exists()
    assert registry.active_records() == ()
    if entry_type == "directory":
        assert original.is_dir()
    else:
        assert original.read_text(encoding="utf-8") == "new"


def test_delete_keeps_record_and_data_when_removal_is_interrupted(tmp_path, monkeypatch):
    """A retry resumes removal from its persisted tombstone after a partial failure."""
    from pylizlib.core.os.snap.storage import retained_originals

    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "config"
    retained = source / "config_bck_ABC123"
    original.write_text("new", encoding="utf-8")
    retained.mkdir()
    (retained / "old.txt").write_text("old", encoding="utf-8")
    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction(
        "snapshot-1",
        "transaction-1",
        "install",
        [{"destination": str(original), "backup": str(retained), "had_original": True}],
    )
    [record] = registry.active_records()
    real_remove = retained_originals.remove_entry

    def interrupt_removal(path):
        raise OSError("simulated interrupted cleanup")

    monkeypatch.setattr(retained_originals, "remove_entry", interrupt_removal)
    with pytest.raises(OSError, match="simulated interrupted cleanup"):
        registry.delete(record.record_id)

    [pending] = registry.active_records()
    tombstone = pending.retained_path
    assert tombstone.name.startswith(".pyliz-delete-")
    assert not retained.exists()
    assert (tombstone / "old.txt").read_text(encoding="utf-8") == "old"

    monkeypatch.setattr(retained_originals, "remove_entry", real_remove)
    registry.delete(record.record_id)

    assert not tombstone.exists()
    assert registry.active_records() == ()
    assert original.read_text(encoding="utf-8") == "new"


def test_delete_rejects_a_reused_retained_path_without_touching_user_data(tmp_path):
    """A user entry replacing a recorded path is never deleted as a retained copy."""
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "config"
    retained = source / "config_bck_ABC123"
    original.write_text("new", encoding="utf-8")
    retained.write_text("old", encoding="utf-8")
    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction(
        "snapshot-1",
        "transaction-1",
        "install",
        [{"destination": str(original), "backup": str(retained), "had_original": True}],
    )
    [record] = registry.active_records()
    retained.unlink()
    retained.write_text("user data", encoding="utf-8")

    with pytest.raises(ValueError, match="identity"):
        registry.delete(record.record_id)

    assert retained.read_text(encoding="utf-8") == "user data"
