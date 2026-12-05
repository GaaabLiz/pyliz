"""Exercise field-based creation and partial edits through the public catalogue."""

from pathlib import Path

import pytest

from pylizlib.core.os.filesystem.locking import FileLock
from pylizlib.core.os.snap import SnapshotBusyError, SnapshotCatalogue, SnapshotSerializer, SnapshotSettings
from pylizlib.core.os.snap.storage.coordination import CATALOGUE_LOCK_FILENAME


def test_catalogue_switch_keeps_previous_path_when_new_path_is_invalid(snapshot_workspace: Path) -> None:
    previous = snapshot_workspace / "previous"
    invalid = snapshot_workspace / "file"
    invalid.touch()
    catalogue = SnapshotCatalogue(previous, SnapshotSettings())
    with pytest.raises(OSError):
        catalogue.set_catalogue_path(invalid)
    assert catalogue.path_catalogue == previous
    assert catalogue.get_all() == []


@pytest.mark.parametrize("old_path_is_file", [False, True])
def test_catalogue_switch_leaves_an_unavailable_old_path_alone(snapshot_workspace: Path, old_path_is_file: bool) -> None:
    previous = snapshot_workspace / "previous"
    new_directory = snapshot_workspace / "new"
    catalogue = SnapshotCatalogue(previous, SnapshotSettings())
    previous.rmdir()
    if old_path_is_file:
        previous.write_text("old location", encoding="utf-8")

    catalogue.set_catalogue_path(new_directory)
    assert catalogue.path_catalogue == new_directory
    assert new_directory.is_dir()
    assert previous.exists() is old_path_is_file
    if old_path_is_file:
        assert previous.read_text(encoding="utf-8") == "old location"


def test_catalogue_switch_rejects_native_lock_contention(snapshot_workspace: Path) -> None:
    previous = snapshot_workspace / "previous"
    destination = snapshot_workspace / "new"
    catalogue = SnapshotCatalogue(previous, SnapshotSettings())

    with FileLock(previous / CATALOGUE_LOCK_FILENAME), pytest.raises(SnapshotBusyError):
        catalogue.set_catalogue_path(destination)

    assert catalogue.path_catalogue == previous
    assert not destination.exists()


def test_create_and_edit_from_fields(snapshot_workspace: Path) -> None:
    first, second, added = (snapshot_workspace / label for label in ("first", "second", "added"))
    for source in (first, second, added):
        source.mkdir()
        (source / "data.txt").write_text(source.name, encoding="utf-8")
    (second / "child").mkdir()
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(folder_id_length=10, backup_path=snapshot_workspace / "backups", backup_pre_modify=True),
    )
    progress = []
    snapshot = catalogue.create_snapshot(
        snap_id="configuration",
        name="Original name",
        desc="Original description",
        author="Original author",
        directory_paths=[str(first), second],
        tags=["original"],
        data={"hidden": "keep", "visible": "old", "obsolete": "remove"},
        progress_callback=progress.append,
    )
    assert progress[-1] == 100
    assert all(len(association.folder_id) == 10 for association in snapshot.directories)
    assert catalogue.get_by_id(snapshot.id) == snapshot
    assert snapshot.capture_completed_at is not None

    original_second = snapshot.directories[1]
    (second / "data.txt").write_text("local change", encoding="utf-8")
    catalogue.settings.folder_id_length = 8
    updated = catalogue.update_snapshot(
        snapshot.id,
        name="New name",
        directory_paths=[second / "child" / "..", added],
        data_updates={"visible": "new"},
        data_remove=["obsolete"],
    )
    retained, new = updated.directories
    assert updated.name == "New name"
    assert updated.desc == snapshot.desc
    assert updated.author == snapshot.author
    assert updated.date_created == snapshot.date_created
    assert updated.capture_completed_at == snapshot.capture_completed_at
    assert updated.tags == ["original"]
    assert updated.data == {"hidden": "keep", "visible": "new"}
    assert retained.folder_id == original_second.folder_id
    assert retained.original_path == original_second.original_path
    assert retained.directory_name == original_second.directory_name
    assert retained.integrity_manifest == original_second.integrity_manifest
    assert retained.mb_size == original_second.mb_size
    assert (retained.index, new.index) == (0, 1)
    assert len(new.folder_id) == 8
    assert new.integrity_manifest is not None
    root = catalogue.path_catalogue / snapshot.id
    assert (root / retained.directory_name / "data.txt").read_text(encoding="utf-8") == "second"
    assert not (root / snapshot.directories[0].directory_name).exists()
    assert (root / new.directory_name / "data.txt").read_text(encoding="utf-8") == "added"
    assert catalogue.get_by_id(snapshot.id) == updated
    assert catalogue.get_backup_count() == 1
    (before_edit,) = catalogue.list_backups(catalogue.settings.backup_path)
    restored_catalogue = SnapshotCatalogue(snapshot_workspace / "restored")
    restored_catalogue.restore_backup(before_edit.path)
    assert restored_catalogue.get_by_id(snapshot.id) == snapshot

    metadata_edit = catalogue.update_snapshot(snapshot.id, desc="", tags=[], data_updates={"hidden": ""})
    assert metadata_edit.directories == updated.directories
    assert metadata_edit.desc == ""
    assert metadata_edit.tags == []
    assert metadata_edit.data == {"hidden": "", "visible": "new"}
    assert catalogue.update_snapshot(snapshot.id, directory_paths=[]).directories == []


def test_invalid_path_edits_leave_the_snapshot_unchanged(snapshot_workspace: Path) -> None:
    source = snapshot_workspace / "source"
    (source / "subdir").mkdir(parents=True)
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue")

    with pytest.raises(ValueError, match="Duplicate snapshot directory"):
        catalogue.create_snapshot(snap_id="duplicate-path", name="Duplicate", directory_paths=[source, source / "subdir" / ".."])
    assert catalogue.get_by_id("duplicate-path") is None

    snapshot = catalogue.create_snapshot(snap_id="configuration", name="Original", directory_paths=[source])
    with pytest.raises(ValueError, match="Duplicate snapshot directory"):
        catalogue.update_snapshot(snapshot.id, name="Duplicate", directory_paths=[source, source / "subdir" / ".."])
    with pytest.raises(FileNotFoundError):
        catalogue.update_snapshot(snapshot.id, name="Missing source", directory_paths=[snapshot_workspace / "missing"])
    with pytest.raises(ValueError, match="No snapshot found"):
        catalogue.update_snapshot("unknown", name="Unknown")

    assert catalogue.get_by_id(snapshot.id) == snapshot
    assert (catalogue.path_catalogue / snapshot.id / snapshot.directories[0].directory_name).is_dir()


def test_confirmed_associations_are_checked_before_backup(snapshot_workspace: Path) -> None:
    """Reject an outdated directory selection before starting its backup or edit."""
    original, changed, requested = (snapshot_workspace / name for name in ("original", "changed", "requested"))
    for source in (original, changed, requested):
        source.mkdir()
        (source / "data.txt").write_text(source.name, encoding="utf-8")
    backups = snapshot_workspace / "backups"
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings(backup_path=backups, backup_pre_modify=True))
    other = SnapshotCatalogue(catalogue.path_catalogue, SnapshotSettings())
    confirmed = catalogue.create_snapshot(snap_id="configuration", name="Original", directory_paths=[original])
    current = other.update_snapshot(confirmed.id, directory_paths=[changed])

    with pytest.raises(ValueError, match="changed in another instance"):
        catalogue.update_snapshot_with_result(confirmed.id, directory_paths=[requested], expected_snapshot=confirmed)

    assert not backups.exists()
    assert catalogue.get_by_id(confirmed.id) == current
    (association,) = current.directories
    assert (catalogue.path_catalogue / current.id / association.directory_name / "data.txt").read_text(encoding="utf-8") == "changed"


def test_catalogue_edit_restores_copies_and_metadata_after_write_failure(snapshot_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Roll back the edit after a failed publication and retain its pre-edit backup."""
    original, replacement = (snapshot_workspace / name for name in ("original", "replacement"))
    for source in (original, replacement):
        source.mkdir()
        (source / "data.txt").write_text(source.name, encoding="utf-8")
    settings = SnapshotSettings(backup_path=snapshot_workspace / "backups", backup_pre_modify=True)
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", settings)
    snapshot = catalogue.create_snapshot(snap_id="configuration", name="Original", directory_paths=[original])
    root = catalogue.path_catalogue / snapshot.id
    original_copy = root / snapshot.directories[0].directory_name
    metadata_path = root / settings.json_filename
    old_metadata = metadata_path.read_bytes()
    write_bytes = SnapshotSerializer.write_bytes
    failed = False

    def fail_active_write(path: Path, contents: bytes) -> None:
        """Interrupt the active metadata write after the original copy is staged."""
        nonlocal failed
        if path == metadata_path and not failed:
            assert not original_copy.exists()
            failed = True
            path.write_bytes(b"interrupted update")
            raise OSError("snapshot metadata write failed")
        write_bytes(path, contents)

    monkeypatch.setattr(SnapshotSerializer, "write_bytes", fail_active_write)
    with pytest.raises(OSError, match="snapshot metadata write failed"):
        catalogue.update_snapshot_with_result(snapshot.id, name="Changed", directory_paths=[replacement])

    assert metadata_path.read_bytes() == old_metadata
    assert (original_copy / "data.txt").read_text(encoding="utf-8") == "original"
    assert [path for path in root.iterdir() if path.is_dir()] == [original_copy]
    assert catalogue.get_by_id(snapshot.id) == snapshot
    assert catalogue.get_backup_count() == 1


def test_local_source_exclusions_keep_recovery_copies_out_of_captures(snapshot_workspace):
    from pylizlib.core.os.snap import SnapshotSettings

    source = snapshot_workspace / "source"
    source.mkdir()
    target = source / "config.txt"
    target.write_text("current")
    recovery = source / ".recovery-one"
    recovery.mkdir()
    old = recovery / "config.txt"
    old.write_text("previous")
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(local_source_excluded_directory_prefixes=(".recovery-",)),
    )
    snapshot = catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[source])
    assert "config.txt" in snapshot.directories[0].integrity_manifest
    assert ".recovery-one" not in snapshot.directories[0].integrity_manifest

    target.unlink()
    plan = catalogue.get_sync_plan(snapshot.id)
    assert source in plan.emptying_paths
    catalogue.sync_with_result(snapshot.id, expected_plan=plan)
    updated = catalogue.get_by_id(snapshot.id)
    assert set(updated.directories[0].integrity_manifest) == {"."}
    assert old.read_text() == "previous"
