"""Regression tests for cleaning only the archives the caller approved."""

from pathlib import Path
from zipfile import ZipFile

import pytest

from pylizlib.core.os.snap import BackupType, SnapshotCatalogue, SnapshotManager, SnapshotSettings


@pytest.mark.parametrize("replace_confirmed", [False, True])
def test_cleanup_preserves_backups_published_after_confirmation(snapshot_workspace, replace_confirmed):
    """Preserve a later archive even if it takes the approved archive's name."""
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(backup_path=snapshot_workspace / "backups", backup_pre_delete=True),
    )
    older = catalogue.create_snapshot(snap_id="older", name="Older", directory_paths=[])
    old_archive = catalogue.delete_with_result(older).backup_path
    assert old_archive is not None
    plan = catalogue.get_backup_cleanup_plan()
    assert plan.paths == (old_archive,)

    newer = catalogue.create_snapshot(snap_id="newer", name="Newer", directory_paths=[])
    new_archive = catalogue.delete_with_result(newer).backup_path
    assert new_archive is not None
    contents = new_archive.read_bytes()
    if replace_confirmed:
        new_archive.replace(old_archive)
        with pytest.raises(ValueError, match="changed or is missing"):
            catalogue.clear_managed_backups(expected_plan=plan)
        assert old_archive.read_bytes() == contents
    else:
        assert catalogue.clear_managed_backups(expected_plan=plan) == 1
        assert not old_archive.exists()
        assert new_archive.read_bytes() == contents


def test_cleanup_validates_every_managed_archive_before_deleting(snapshot_workspace: Path) -> None:
    """Keep every selected backup when even the last selected file has changed."""
    backups = snapshot_workspace / "backups"
    settings = SnapshotSettings(backup_path=backups)
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", settings)
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[])
    manager = SnapshotManager(snapshot, catalogue.path_catalogue, settings)
    modern = manager.create_backup(backups, "beforeEdit", BackupType.SNAPSHOT_DIRECTORY)
    legacy = backups / "backup_preinstall_sample_ad.zip"
    unrelated = backups / "unrelated.data"
    for path in (legacy, unrelated):
        with ZipFile(path, "w") as archive:
            archive.writestr("file.txt", "saved contents")
    exported = manager.create_backup(backups, "export", BackupType.SNAPSHOT_DIRECTORY, is_export=True)
    renamed_export = exported.rename(backups / "backup_export_sample_sd_20260102_030405.zip")

    plan = catalogue.get_backup_cleanup_plan()
    assert set(plan.paths) == {modern, legacy}
    first, last = plan.paths
    first_contents = first.read_bytes()
    with ZipFile(last, "a") as archive:
        archive.writestr("late-change.txt", "changed after confirmation")

    with pytest.raises(ValueError, match="changed or is missing"):
        catalogue.clear_managed_backups(expected_plan=plan)

    assert first.read_bytes() == first_contents
    assert all(path.is_file() for path in (last, unrelated, renamed_export))
