"""Ensure local sync uses the confirmed sources and preserves existing captures on failure."""

from pathlib import Path

import pytest

from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotSettings, SourceChangedError
from pylizlib.core.os.snap.operations.backup.service import SnapshotArchiveService


@pytest.fixture
def populated_snapshot(snapshot_workspace):
    paths = [snapshot_workspace / name for name in ("first", "second")]
    for path in paths:
        path.mkdir()
        (path / "data").write_text("captured")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=paths)
    captured_root = catalogue.get_snap_directory_path(snapshot)
    stored = [captured_root / association.directory_name for association in snapshot.directories]
    return catalogue, snapshot.id, paths, stored


def test_missing_source_blocks_the_whole_update(populated_snapshot):
    catalogue, snap_id, paths, stored = populated_snapshot
    (paths[0] / "data").write_text("modified")
    (paths[1] / "data").unlink()
    paths[1].rmdir()

    for action in (catalogue.get_sync_plan, catalogue.sync_with_result):
        with pytest.raises(FileNotFoundError, match="does not exist"):
            action(snap_id)

    assert [(path / "data").read_text() for path in stored] == ["captured", "captured"]


def test_sync_omits_identity_verified_external_retained_entry(populated_snapshot):
    catalogue, snap_id, paths, stored = populated_snapshot
    retained = paths[0] / ".snappy-copy-retained"
    retained.mkdir()
    (retained / "old.txt").write_text("old", encoding="utf-8")
    info = retained.lstat()
    exclusions = ((retained, info.st_dev, info.st_ino),)

    plan = catalogue.get_sync_plan(snap_id, additional_excluded_source_entries=exclusions)
    assert plan.additional_excluded_source_entries == exclusions
    catalogue.sync_with_result(snap_id, expected_plan=plan)

    updated = catalogue.get_by_id(snap_id)
    assert updated is not None
    assert set(updated.directories[0].integrity_manifest) == {".", "data"}
    assert not (stored[0] / retained.name).exists()
    assert (retained / "old.txt").read_text(encoding="utf-8") == "old"


def test_sync_rejects_external_exclusion_after_path_identity_changes(populated_snapshot):
    catalogue, snap_id, paths, stored = populated_snapshot
    source = paths[0]
    retained = source / ".snappy-copy-retained"
    retained.mkdir()
    (retained / "old.txt").write_text("old", encoding="utf-8")
    info = retained.lstat()
    exclusion = (retained, info.st_dev, info.st_ino)
    plan = catalogue.get_sync_plan(snap_id, additional_excluded_source_entries=(exclusion,))

    moved = retained.with_name("moved-retained-copy")
    retained.rename(moved)
    retained.mkdir()
    (retained / "user.txt").write_text("user data", encoding="utf-8")
    with pytest.raises(SourceChangedError, match="local folders or the update impact changed"):
        catalogue.sync_with_result(
            snap_id,
            expected_plan=plan,
            additional_excluded_source_entries=(exclusion,),
        )

    assert (retained / "user.txt").read_text(encoding="utf-8") == "user data"
    assert (moved / "old.txt").read_text(encoding="utf-8") == "old"
    assert (stored[0] / "data").read_text(encoding="utf-8") == "captured"


@pytest.mark.parametrize("keep_subfolders", [False, True])
def test_existing_empty_source_requires_confirmation(populated_snapshot, keep_subfolders):
    catalogue, snap_id, paths, stored = populated_snapshot
    (paths[1] / "data").unlink()
    if keep_subfolders:
        (paths[1] / "nested" / "empty").mkdir(parents=True)
    plan = catalogue.get_sync_plan(snap_id)
    assert plan.paths == tuple(paths)
    assert plan.emptying_paths == (paths[1],)

    with pytest.raises(ValueError, match="Empty local folders"):
        catalogue.sync_with_result(snap_id)
    assert (stored[1] / "data").read_text() == "captured"

    catalogue.sync_with_result(snap_id, expected_plan=plan)
    assert not (stored[1] / "data").exists()
    assert (stored[1] / "nested" / "empty").is_dir() is keep_subfolders
    assert catalogue.get_sync_plan(snap_id).emptying_paths == ()


@pytest.mark.parametrize("change", ["missing", "empty_mount_point"])
@pytest.mark.parametrize("when", ["after_confirmation", "during_staging"])
def test_sync_aborts_if_a_source_disappears_or_is_recreated(populated_snapshot, monkeypatch, change, when):
    catalogue, snap_id, paths, stored = populated_snapshot
    (paths[0] / "data").write_text("modified")
    plan = catalogue.get_sync_plan(snap_id)
    source = paths[1]

    def disconnect():
        source.rename(source.with_name("disconnected"))
        if change == "empty_mount_point":
            source.mkdir()

    if when == "after_confirmation":
        disconnect()
    else:
        strategy_type = type(catalogue.settings.copy_strategy)
        original_copy = strategy_type.copy_directory

        def copy_then_disconnect(self, src, dst, **kwargs):
            result = original_copy(self, src, dst, **kwargs)
            if Path(src) == source:
                disconnect()
            return result

        monkeypatch.setattr(strategy_type, "copy_directory", copy_then_disconnect)

    error = FileNotFoundError if change == "missing" else SourceChangedError
    with pytest.raises(error):
        catalogue.sync_with_result(snap_id, expected_plan=plan)
    assert [(path / "data").read_text() for path in stored] == ["captured", "captured"]
    assert not list(catalogue.path_catalogue.rglob("journal.json"))


def test_sync_checks_empty_staging_even_if_live_source_returns(populated_snapshot, monkeypatch):
    catalogue, snap_id, paths, stored = populated_snapshot
    plan = catalogue.get_sync_plan(snap_id)
    source_file = paths[1] / "data"
    (paths[1] / "nested" / "empty").mkdir(parents=True)
    strategy_type = type(catalogue.settings.copy_strategy)
    original_copy = strategy_type.copy_directory

    def briefly_empty_source(self, src, dst, **kwargs):
        if Path(src) != source_file.parent:
            return original_copy(self, src, dst, **kwargs)
        source_file.unlink()
        try:
            return original_copy(self, src, dst, **kwargs)
        finally:
            source_file.write_text("captured")

    monkeypatch.setattr(strategy_type, "copy_directory", briefly_empty_source)
    with pytest.raises(SourceChangedError, match="staged update would empty"):
        catalogue.sync_with_result(snap_id, expected_plan=plan)
    assert (stored[1] / "data").read_text() == "captured"


@pytest.mark.parametrize("during_backup", [False, True], ids=["before_backup", "during_backup"])
def test_sync_rechecks_confirmed_sources_around_automatic_backup(populated_snapshot, monkeypatch, during_backup):
    catalogue, snap_id, paths, stored = populated_snapshot
    backups = catalogue.path_catalogue.parent / "backups"
    catalogue.settings.backup_path = backups
    catalogue.settings.backup_pre_modify = True
    plan = catalogue.get_sync_plan(snap_id)
    source_file = paths[1] / "data"
    metadata = stored[0].parent / catalogue.settings.json_filename
    old_metadata = metadata.read_bytes()

    if during_backup:
        create_backup = SnapshotArchiveService.create_backup

        def back_up_then_empty_source(self, *args, **kwargs):
            archive = create_backup(self, *args, **kwargs)
            source_file.unlink()
            return archive

        monkeypatch.setattr(SnapshotArchiveService, "create_backup", back_up_then_empty_source)
    else:
        source_file.unlink()

    def unexpected_copy(*args, **kwargs):
        pytest.fail("Synchronization started copying after the confirmed plan changed.")

    monkeypatch.setattr(type(catalogue.settings.copy_strategy), "copy_directory", unexpected_copy)
    with pytest.raises(SourceChangedError, match="local folders or the update impact changed"):
        catalogue.sync_with_result(snap_id, expected_plan=plan)

    archives = list(backups.glob("*.zip"))
    if during_backup:
        assert len(archives) == 1
        assert "beforeUpdateLocal" in archives[0].name
    else:
        assert archives == []
    assert (stored[1] / "data").read_text() == "captured"
    assert metadata.read_bytes() == old_metadata


def test_nested_zero_byte_file_is_not_an_empty_source(populated_snapshot):
    catalogue, snap_id, paths, stored = populated_snapshot
    (paths[1] / "data").unlink()
    nested = paths[1] / "nested"
    nested.mkdir()
    (nested / "empty-file").touch()

    assert catalogue.get_sync_plan(snap_id).emptying_paths == ()
    catalogue.sync_with_result(snap_id)
    assert (stored[1] / "nested" / "empty-file").is_file()
