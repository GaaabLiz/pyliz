"""Installed-destination history remains scoped to each snapshot and removal outcome."""

import shutil
from pathlib import Path

import pytest

from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotSettings
from pylizlib.core.os.snap.copy_strategy import SourceChangedError
from pylizlib.core.os.snap.storage.install_registry import InstalledCopyRegistry


def test_reusing_deleted_snapshot_id_does_not_reuse_installed_paths(snapshot_workspace: Path) -> None:
    """A new snapshot cannot automatically remove paths installed by its deleted predecessor."""
    old_target = snapshot_workspace / "old-target"
    old_target.mkdir()
    (old_target / "old.txt").write_text("old installation", encoding="utf-8")
    new_source = snapshot_workspace / "new-source"
    new_source.mkdir()
    (new_source / "new.txt").write_text("new snapshot", encoding="utf-8")
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(backup_path=snapshot_workspace / "backups"),
    )

    old_snapshot = catalogue.create_snapshot(snap_id="reused", name="Old", directory_paths=[old_target])
    catalogue.install(old_snapshot)
    catalogue.delete(old_snapshot)
    assert old_target.is_dir()

    new_snapshot = catalogue.create_snapshot(snap_id="reused", name="New", directory_paths=[new_source])
    assert catalogue.get_removable_paths(new_snapshot.id) == []
    result = catalogue.remove_installed_copies_with_result(new_snapshot.id)

    assert result.backup_path is None
    assert old_target.is_dir()


def test_remove_rejects_destinations_installed_after_confirmation(snapshot_workspace: Path) -> None:
    first = snapshot_workspace / "first"
    second = snapshot_workspace / "second"
    for path in (first, second):
        path.mkdir()
        (path / "payload").write_text(path.name, encoding="utf-8")
    backups = snapshot_workspace / "backups"
    settings = SnapshotSettings(backup_path=backups)
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", settings)
    other_instance = SnapshotCatalogue(catalogue.path_catalogue, settings)
    snapshot = catalogue.create_snapshot(snap_id="shared", name="Shared", directory_paths=[first])
    catalogue.install(snapshot)
    confirmed = catalogue.get_removable_paths(snapshot.id)
    assert confirmed == [first]

    updated = other_instance.update_snapshot(snapshot.id, directory_paths=[second])
    other_instance.install(updated)
    with pytest.raises(ValueError, match="installed folders changed"):
        catalogue.remove_installed_copies_with_result(snapshot.id, expected_paths=confirmed)

    assert first.is_dir()
    assert second.is_dir()
    assert not backups.exists()

    refreshed = catalogue.get_removable_paths(snapshot.id)
    assert refreshed is not None and set(refreshed) == {first, second}
    assert catalogue.remove_installed_copies_with_result(snapshot.id, expected_paths=refreshed).backup_path is not None
    assert not first.exists()
    assert not second.exists()


def test_verified_installed_copy_backup_cancels_removal_when_contents_changed(snapshot_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = snapshot_workspace / "installed"
    target.mkdir()
    (target / "payload").write_text("current", encoding="utf-8")
    backups = snapshot_workspace / "backups"
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings(backup_path=backups))
    snapshot = catalogue.create_snapshot(snap_id="verified", name="Verified", directory_paths=[target])
    catalogue.install(snapshot)
    registry = InstalledCopyRegistry(catalogue.path_catalogue)

    def report_mismatch(*_args, **_kwargs):
        raise SourceChangedError("installed folder differs from backup")

    monkeypatch.setattr(
        "pylizlib.core.os.snap.operations.removal.installed.verify_displaced_sources",
        report_mismatch,
    )

    with pytest.raises(SourceChangedError, match="differs from backup"):
        catalogue.remove_installed_copies_with_result(
            snapshot.id,
            expected_paths=[target],
            verify_backup=True,
        )

    assert target.is_dir()
    assert registry.get(snapshot.id) is not None
    assert catalogue.get_backup_count() == 1


@pytest.mark.parametrize("interrupted", [False, True], ids=["reported_error", "interrupted"])
def test_remove_tracks_registry_state_when_deletion_raises_after_removing_a_directory(snapshot_workspace: Path, monkeypatch: pytest.MonkeyPatch, interrupted: bool) -> None:
    """Reconcile a reported failure and retain a pending record on interruption."""
    first, second = (snapshot_workspace / name for name in ("first", "second"))
    for path in (first, second):
        path.mkdir()
        (path / "payload").write_text(path.name, encoding="utf-8")

    settings = SnapshotSettings(backup_path=snapshot_workspace / "backups")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", settings)
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[first, second])
    catalogue.install(snapshot)
    registry = InstalledCopyRegistry(catalogue.path_catalogue)
    remove_tree = shutil.rmtree
    failure = SystemExit("removal interrupted") if interrupted else OSError("removal reported an error after deletion")

    def delete_then_raise(path, *args, **kwargs):
        remove_tree(path, *args, **kwargs)
        if Path(path) == first:
            raise failure

    monkeypatch.setattr(shutil, "rmtree", delete_then_raise)

    with pytest.raises(SystemExit if interrupted else ExceptionGroup) as raised:
        catalogue.remove_installed_copies_with_result(snapshot.id)

    assert not first.exists()
    assert catalogue.get_backup_count() == 1
    records = registry.get(snapshot.id)
    if interrupted:
        assert raised.value is failure
        assert second.is_dir()
        assert [(record.path, record.state) for record in records] == [(first, "removing"), (second, "installed")]
        with pytest.raises(RuntimeError, match="previous removal was interrupted"):
            catalogue.get_removable_paths(snapshot.id)
    else:
        assert raised.value.exceptions == (failure,)
        assert failure.__notes__ == [f"The directory is absent and was unregistered: {first}"]
        assert not second.exists()
        assert records == []


def test_duplicate_preserves_capture_without_inheriting_registered_paths(snapshot_workspace: Path) -> None:
    """A duplicate keeps the captured data and starts with no installed paths."""
    source = snapshot_workspace / "source"
    source.mkdir()
    (source / "payload").write_bytes(b"captured")
    settings = SnapshotSettings(json_filename="metadata.json")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", settings)
    original = catalogue.create_snapshot(snap_id="original", name="Original", directory_paths=[source])
    catalogue.install(original)
    (source / "payload").write_bytes(b"local changes")

    catalogue.duplicate_by_id(original.id)

    (duplicate,) = [snapshot for snapshot in catalogue.get_all() if snapshot.id != original.id]
    assert duplicate.capture_completed_at == original.capture_completed_at
    assert catalogue.get_removable_paths(original.id) == [source]
    assert catalogue.get_removable_paths(duplicate.id) == []
    duplicate_path = catalogue.get_snap_directory_path(duplicate)
    assert duplicate_path is not None
    assert (duplicate_path / settings.json_filename).is_file()
    (association,) = duplicate.directories
    assert (duplicate_path / association.directory_name / "payload").read_bytes() == b"captured"
