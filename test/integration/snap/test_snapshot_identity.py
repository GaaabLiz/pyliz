"""Identity distinguishes the same snapshot from a newly published tree."""

from pathlib import Path

from pylizlib.core.os.snap import SnapshotCatalogue


def test_identity_survives_edits_but_changes_after_recreation(snapshot_workspace: Path) -> None:
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue")
    original = catalogue.create_snapshot(snap_id="same", name="Original", directory_paths=[])
    identity = catalogue.snapshot_identity("same", provision=True)
    assert identity and catalogue.snapshot_identity("same", provision=True) == identity
    other_client = SnapshotCatalogue(catalogue.path_catalogue)
    other_client.update_snapshot_with_result("same", name="Updated", expected_snapshot=original)
    assert catalogue.snapshot_identity("same") == identity
    assert other_client.snapshot_identity("same") == identity
    updated = catalogue.get_by_id("same")
    catalogue.delete(updated)
    catalogue.create_snapshot(snap_id="same", name="Replacement", directory_paths=[])
    assert catalogue.snapshot_identity("same") != identity


def test_missing_legacy_identity_is_not_silently_recreated_on_read(snapshot_workspace: Path) -> None:
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue")
    catalogue.create_snapshot(snap_id="same", name="Original", directory_paths=[])
    catalogue.snapshot_identity("same", provision=True)
    marker = catalogue.path_catalogue / "same" / ".pyliz_client_paths" / ".snapshot-instance"
    marker.unlink()
    assert catalogue.snapshot_identity("same") is None
    assert catalogue.snapshot_identity("same", provision=True)


def test_duplicate_and_restore_receive_new_identities(snapshot_workspace: Path) -> None:
    from pylizlib.core.os.snap import BackupType, SnapshotManager, SnapshotSettings

    backups = snapshot_workspace / "backups"
    backups.mkdir()
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings(backup_path=backups))
    snapshot = catalogue.create_snapshot(snap_id="same", name="Original", directory_paths=[])
    original_id = catalogue.snapshot_identity("same", provision=True)
    archive = SnapshotManager(snapshot, catalogue.path_catalogue, catalogue.settings).create_backup(
        backups, "test", BackupType.SNAPSHOT_DIRECTORY
    )
    catalogue.duplicate_by_id("same")
    duplicate = next(item for item in catalogue.get_all() if item.id != "same")
    assert catalogue.snapshot_identity(duplicate.id, provision=True) != original_id
    catalogue.restore_backup(archive)
    assert catalogue.snapshot_identity("same") != original_id


def test_identity_survives_association_update(snapshot_workspace: Path) -> None:
    first, second = snapshot_workspace / "first", snapshot_workspace / "second"
    first.mkdir()
    second.mkdir()
    (first / "file.txt").write_text("first")
    (second / "file.txt").write_text("second")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue")
    snapshot = catalogue.create_snapshot(snap_id="same", name="Original", directory_paths=[first])
    identity = catalogue.snapshot_identity("same", provision=True)
    catalogue.update_snapshot_with_result("same", directory_paths=[second], expected_snapshot=snapshot)
    assert catalogue.snapshot_identity("same") == identity
