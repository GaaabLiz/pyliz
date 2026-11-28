"""Regression tests for cleaning only the archives the caller approved."""

import pytest

from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotSettings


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
