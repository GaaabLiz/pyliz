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
    consumer = RetainedOriginalRegistry(tmp_path / "consumer")
    identity = retained.stat()
    entry = (retained, identity.st_dev, identity.st_ino)
    assert entry in consumer.active_source_entries()

    moved = source / "previous-copy"
    retained.rename(moved)
    retained.write_text("user-created data", encoding="utf-8")

    assert entry not in consumer.active_source_entries()
    assert registry.paths_below((source,)) == ()
    assert moved.read_text(encoding="utf-8") == "old content"
    assert retained.read_text(encoding="utf-8") == "user-created data"


def test_legacy_catalogue_records_are_promoted_to_shared_exclusions(tmp_path):
    catalogue_a = tmp_path / "catalogue-a"
    catalogue_a.mkdir()
    catalogue_b = tmp_path / "catalogue-b"
    catalogue_b.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "settings.txt"
    original.write_text("new content", encoding="utf-8")
    retained = source / "settings.txt_bck_ABC123"
    retained.write_text("old content", encoding="utf-8")
    registry_a = RetainedOriginalRegistry.for_catalogue(catalogue_a, SnapshotSettings())
    registry_a.register_transaction(
        "snapshot-1",
        "transaction-1",
        "install",
        [{"destination": str(original), "backup": str(retained), "had_original": True}],
    )

    # Simulate the per-catalogue registry created by a release before the shared index.
    local = registry_a._read()
    local["records"][0].pop("catalogue_path")
    registry_a._write(local)
    shared = registry_a._read_document(registry_a.shared_path)
    shared["records"] = []
    registry_a._write_document(registry_a.shared_path, shared)

    assert registry_a.paths_below((source,)) == (retained,)
    registry_b = RetainedOriginalRegistry.for_catalogue(catalogue_b, SnapshotSettings())
    assert registry_b.paths_below((source,)) == (retained,)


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
    other_catalogue = RetainedOriginalRegistry.for_catalogue(tmp_path / "other-catalogue", SnapshotSettings())
    assert other_catalogue.paths_below((source,)) == ()
    if entry_type == "directory":
        assert original.is_dir()
    else:
        assert original.read_text(encoding="utf-8") == "new"


@pytest.mark.parametrize("nested_owner_is_other_catalogue", [False, True])
def test_delete_parent_retained_original_preserves_nested_registered_copy(tmp_path, nested_owner_is_other_catalogue):
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    nested_catalogue = tmp_path / "other-catalogue" if nested_owner_is_other_catalogue else catalogue
    if nested_owner_is_other_catalogue:
        nested_catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    (source / "current.txt").write_text("current", encoding="utf-8")
    nested_retained = source / "current.txt_bck_inner"
    nested_retained.mkdir()
    (nested_retained / "old.txt").write_text("old", encoding="utf-8")

    nested_registry = RetainedOriginalRegistry.for_catalogue(nested_catalogue, SnapshotSettings())
    nested_registry.register_transaction(
        "snapshot-inner",
        "transaction-inner",
        "install",
        [
            {
                "destination": str(source / "current.txt"),
                "backup": str(nested_retained),
                "had_original": True,
            }
        ],
    )

    parent_retained = tmp_path / "source_bck_outer"
    source.rename(parent_retained)
    source.mkdir()
    (source / "current.txt").write_text("replacement", encoding="utf-8")
    parent_registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    parent_registry.register_transaction(
        "snapshot-outer",
        "transaction-outer",
        "install",
        [
            {
                "destination": str(source),
                "backup": str(parent_retained),
                "had_original": True,
            }
        ],
    )
    parent_record = next(record for record in parent_registry.active_records() if record.operation_id == "transaction-outer")
    nested_record = next(record for record in nested_registry.active_records() if record.operation_id == "transaction-inner")
    assert nested_record.retained_path == parent_retained / nested_retained.name

    with pytest.raises(ValueError, match="separately registered retained originals"):
        parent_registry.delete(parent_record.record_id)

    nested_copy = parent_retained / nested_retained.name
    assert (nested_copy / "old.txt").read_text(encoding="utf-8") == "old"
    assert (source / "current.txt").read_text(encoding="utf-8") == "replacement"
    still_parent = next(record for record in parent_registry.active_records() if record.record_id == parent_record.record_id)
    still_nested = next(record for record in nested_registry.active_records() if record.record_id == nested_record.record_id)
    assert still_parent.retained_path == parent_retained
    assert still_nested.retained_path == parent_retained / nested_retained.name


def test_parent_replacement_rebases_nested_records_across_catalogues(tmp_path):
    catalogue_a = tmp_path / "catalogue-a"
    catalogue_b = tmp_path / "catalogue-b"
    catalogue_a.mkdir()
    catalogue_b.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    current = source / "config"
    current.write_text("current", encoding="utf-8")
    nested_retained = source / "config_bck_inner"
    nested_retained.write_text("previous", encoding="utf-8")

    registry_a = RetainedOriginalRegistry.for_catalogue(catalogue_a, SnapshotSettings())
    registry_a.register_transaction(
        "snapshot-a",
        "transaction-a",
        "install",
        [{"destination": str(current), "backup": str(nested_retained), "had_original": True}],
    )

    parent_retained = tmp_path / "source_bck_outer"
    source.rename(parent_retained)
    source.mkdir()
    (source / "config").write_text("replacement", encoding="utf-8")
    registry_b = RetainedOriginalRegistry.for_catalogue(catalogue_b, SnapshotSettings())
    registry_b.register_transaction(
        "snapshot-b",
        "transaction-b",
        "install",
        [{"destination": str(source), "backup": str(parent_retained), "had_original": True}],
    )

    [inner] = registry_a.active_records()
    [outer] = registry_b.active_records()
    assert inner.retained_path == parent_retained / nested_retained.name
    assert inner.retained_path.read_text(encoding="utf-8") == "previous"
    with pytest.raises(ValueError, match="separately registered retained originals"):
        registry_b.delete(outer.record_id)

    registry_a.delete(inner.record_id)

    assert not inner.retained_path.exists()
    assert (parent_retained / "config").read_text(encoding="utf-8") == "current"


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
    assert pending.status == "delete_pending"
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


@pytest.mark.parametrize(("replacement", "expected_status"), [("missing", "missing"), ("changed", "identity_changed")])
def test_inspection_keeps_stale_references_available_for_manual_review(tmp_path, replacement, expected_status):
    """Missing and reused paths remain inspectable without becoming active exclusions."""
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "config"
    retained = source / "config_bck_ABC123"
    original.write_text("new", encoding="utf-8")
    retained.write_text("old", encoding="utf-8")
    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction("snapshot-1", "transaction-1", "install", [{"destination": str(original), "backup": str(retained), "had_original": True}])
    [registered] = registry.active_records()

    retained.unlink()
    if replacement == "changed":
        retained.write_text("user data", encoding="utf-8")

    [stale] = registry.inspect_records()

    assert stale.record_id == registered.record_id
    assert stale.status == expected_status
    assert registry.active_records() == ()
    assert registry.active_paths() == ()


def test_forget_reference_removes_registry_only_and_preserves_reused_path(tmp_path):
    """An explicit stale-reference removal never deletes a user entry at the old name."""
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "config"
    retained = source / "config_bck_ABC123"
    original.write_text("new", encoding="utf-8")
    retained.write_text("old", encoding="utf-8")
    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction("snapshot-1", "transaction-1", "install", [{"destination": str(original), "backup": str(retained), "had_original": True}])
    [registered] = registry.active_records()
    retained.unlink()
    retained.write_text("user data", encoding="utf-8")

    registry.forget_reference(registered.record_id)

    assert registry.inspect_records() == ()
    assert registry._read()["records"] == []
    assert all(record["record_id"] != registered.record_id for record in registry._read_shared()["records"])
    assert retained.read_text(encoding="utf-8") == "user data"
    assert original.read_text(encoding="utf-8") == "new"


def test_forget_reference_is_retryable_after_registry_write_failure(tmp_path, monkeypatch):
    """A durable intent keeps a failed reference removal visible and safe to retry."""
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "config"
    retained = source / "config_bck_ABC123"
    original.write_text("new", encoding="utf-8")
    retained.write_text("old", encoding="utf-8")
    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction("snapshot-1", "transaction-1", "install", [{"destination": str(original), "backup": str(retained), "had_original": True}])
    [registered] = registry.active_records()
    retained.unlink()

    real_write = registry._write

    def fail_local_update(_data):
        raise OSError("simulated registry update failure")

    monkeypatch.setattr(registry, "_write", fail_local_update)
    with pytest.raises(OSError, match="simulated registry update failure"):
        registry.forget_reference(registered.record_id)

    [pending] = registry.inspect_records()
    assert pending.status == "forget_pending"
    assert retained.exists() is False

    monkeypatch.setattr(registry, "_write", real_write)
    registry.forget_reference(registered.record_id)

    assert registry.inspect_records() == ()
    assert registry._read()["records"] == []
    assert all(record["record_id"] != registered.record_id for record in registry._read_shared()["records"])


def test_forget_reference_refuses_a_still_valid_copy(tmp_path):
    """Valid retained data must use identity-checked deletion, not reference removal."""
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "config"
    retained = source / "config_bck_ABC123"
    original.write_text("new", encoding="utf-8")
    retained.write_text("old", encoding="utf-8")
    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction("snapshot-1", "transaction-1", "install", [{"destination": str(original), "backup": str(retained), "had_original": True}])
    [registered] = registry.active_records()

    with pytest.raises(ValueError, match="still matches"):
        registry.forget_reference(registered.record_id)

    assert retained.read_text(encoding="utf-8") == "old"


def test_register_transaction_retry_preserves_original_record_timestamp(tmp_path):
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    destination = source / "config"
    retained = source / "config_bck_ABC123"
    destination.write_text("new", encoding="utf-8")
    retained.write_text("old", encoding="utf-8")
    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    entries = [{"destination": str(destination), "backup": str(retained), "had_original": True}]

    registry.register_transaction("snapshot-1", "transaction-1", "restore_associations_manifest", entries)
    [original_record] = registry.active_records()
    registry.register_transaction("snapshot-1", "transaction-1", "restore_associations_manifest", entries)
    [retried_record] = registry.active_records()

    assert retried_record.record_id == original_record.record_id
    assert retried_record.created_at == original_record.created_at


def test_nested_record_lookup_follows_identity_after_external_move(tmp_path):
    owner = RetainedOriginalRegistry(tmp_path / "catalogue")
    owner.path.parent.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    retained = source / "original_bck"
    retained.write_text("original", encoding="utf-8")
    owner.register_transaction(
        "snapshot",
        "install",
        "install",
        [{"destination": str(source / "original"), "backup": str(retained), "had_original": True}],
    )
    record_id = owner.active_records()[0].record_id
    recovery = tmp_path / "previous"
    source.rename(recovery)

    other = RetainedOriginalRegistry(tmp_path / "other_catalogue")
    assert other.nested_record_ids(recovery) == (record_id,)


def test_external_removal_check_preserves_data_before_and_after_staging(tmp_path):
    registry = RetainedOriginalRegistry(tmp_path / "catalogue")
    registry.path.parent.mkdir()
    original = tmp_path / "original"
    retained = tmp_path / "original_bck"
    retained.mkdir()
    (retained / "child").write_text("previous", encoding="utf-8")
    registry.register_transaction(
        "snapshot",
        "install",
        "install",
        [{"destination": str(original), "backup": str(retained), "had_original": True}],
    )
    [record] = registry.active_records()

    def reject(path):
        assert (path / "child").read_text(encoding="utf-8") == "previous"
        raise ValueError("externally managed recovery")

    with pytest.raises(ValueError, match="externally managed recovery"):
        registry.delete(record.record_id, validate_removal=reject)
    assert retained.exists()

    def reject_staged(path):
        if path != retained:
            reject(path)

    with pytest.raises(ValueError, match="externally managed recovery"):
        registry.delete(record.record_id, validate_removal=reject_staged)
    [pending] = registry.inspect_records()
    assert pending.status == "delete_pending"
    with pytest.raises(ValueError, match="externally managed recovery"):
        registry.delete(record.record_id, validate_removal=reject)
    registry.delete(record.record_id)
    assert not pending.retained_path.exists()


def test_reused_inode_with_different_birthtime_is_not_deleted(tmp_path, monkeypatch):
    from pylizlib.core.os.snap.storage import retained_originals

    registry = RetainedOriginalRegistry(tmp_path / "catalogue")
    registry.path.parent.mkdir()
    original = tmp_path / "original"
    retained = tmp_path / "original_bck"
    retained.write_text("previous", encoding="utf-8")
    monkeypatch.setattr(retained_originals, "birthtime_ns", lambda *_: 10)
    registry.register_transaction(
        "snapshot",
        "install",
        "install",
        [{"destination": str(original), "backup": str(retained), "had_original": True}],
    )
    [record] = registry.active_records()
    monkeypatch.setattr(retained_originals, "birthtime_ns", lambda *_: 20)

    assert registry.inspect_records()[0].status == "identity_changed"
    with pytest.raises(ValueError, match="changed identity"):
        registry.delete(record.record_id)
    assert retained.read_text(encoding="utf-8") == "previous"
