"""Verify that catalogue results report the archive actually produced."""

from pathlib import Path
from zipfile import ZipFile

import pytest

from pylizlib.core.os.snap import BackupType, SnapshotCatalogue, SnapshotManager, SnapshotSettings, SourceChangedError
from pylizlib.core.os.snap.operations.backup.service import SnapshotArchiveService
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry


def test_install_reports_skipped_and_partial_backups(snapshot_workspace: Path) -> None:
    saved, missing = (snapshot_workspace / label for label in ("saved", "missing"))
    for folder in (saved, missing):
        folder.mkdir()
        (folder / "captured.txt").write_text("captured contents", encoding="utf-8")
    backups = snapshot_workspace / "backups"
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(backup_path=backups, backup_pre_install=True),
    )
    snap = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[saved, missing])
    for folder in (saved, missing):
        (folder / "captured.txt").unlink()
        folder.rmdir()

    result = catalogue.install_with_result(snap)
    assert result.backup_path is None
    assert catalogue.get_backup_count() == 0
    assert (saved / "captured.txt").is_file()
    assert (missing / "captured.txt").is_file()

    (saved / "captured.txt").write_text("local contents", encoding="utf-8")
    (missing / "captured.txt").unlink()
    missing.rmdir()
    result = catalogue.install_with_result(snap)
    archive = result.backup_path
    assert archive is not None and archive.parent == backups
    assert catalogue.list_backups(backups)[0].path == archive
    with ZipFile(archive) as backup:
        files = [name for name in backup.namelist() if name.endswith("/captured.txt")]
        assert len(files) == 1
        assert backup.read(files[0]) == b"local contents"
    assert (missing / "captured.txt").is_file()
    assert (saved / "captured.txt").read_text(encoding="utf-8") == "captured contents"


def test_failed_automatic_backup_stops_install(snapshot_workspace: Path) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    local_file = source / "data.txt"
    local_file.write_text("captured", encoding="utf-8")
    blocked_backup_directory = snapshot_workspace / "backups"
    blocked_backup_directory.touch()
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(backup_path=blocked_backup_directory, backup_pre_install=True),
    )
    snap = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    local_file.write_text("local", encoding="utf-8")

    with pytest.raises(FileExistsError):
        catalogue.install_with_result(snap)
    assert local_file.read_text(encoding="utf-8") == "local"
    assert snap.date_last_used is None


@pytest.mark.parametrize("clear_destination", [True, False])
def test_install_backs_up_changes_made_during_staging(snapshot_workspace: Path, clear_destination: bool) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    file = source / "data.txt"
    file.write_text("captured", encoding="utf-8")
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(
            backup_path=snapshot_workspace / "backups",
            backup_pre_install=True,
        ),
    )
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    file.write_text("before staging", encoding="utf-8")

    def during_staging(_progress: int) -> None:
        file.write_text("written during staging", encoding="utf-8")

    result = catalogue.install_with_result(snapshot, clear_destination=clear_destination, progress_callback=during_staging)
    assert file.read_text(encoding="utf-8") == "captured"
    assert result.backup_path is not None
    catalogue.restore_backup(result.backup_path)
    assert file.read_text(encoding="utf-8") == "written during staging"


@pytest.mark.parametrize("clear_destination", [True, False])
def test_install_rolls_back_if_a_displaced_file_changed_after_backup(snapshot_workspace: Path, monkeypatch: pytest.MonkeyPatch, clear_destination: bool) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    file = source / "data.txt"
    file.write_text("captured", encoding="utf-8")
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(
            backup_path=snapshot_workspace / "backups",
            backup_pre_install=True,
        ),
    )
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    file.write_text("before", encoding="utf-8")
    create_backup = SnapshotArchiveService.create_backup_for_existing_associations

    def write_late(self, *args, **kwargs):
        result = create_backup(self, *args, **kwargs)
        file.write_text("edited", encoding="utf-8")
        return result

    monkeypatch.setattr(SnapshotArchiveService, "create_backup_for_existing_associations", write_late)
    with pytest.raises(SourceChangedError, match="changed after backup"):
        catalogue.install_with_result(snapshot, clear_destination=clear_destination)
    assert file.read_text(encoding="utf-8") == "edited"
    assert catalogue.get_by_id(snapshot.id).date_last_used is None


@pytest.mark.parametrize("enabled", [False, True])
def test_edit_sync_and_delete_report_only_their_own_backups(snapshot_workspace: Path, enabled: bool) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    backups = snapshot_workspace / "backups"
    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(backup_path=backups, backup_pre_modify=enabled, backup_pre_delete=enabled),
    )
    snap = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])

    edited = catalogue.update_snapshot_with_result(snap.id, name="Edited")
    assert edited.snapshot == catalogue.get_by_id(snap.id)
    assert edited.snapshot.name == "Edited"
    synced = catalogue.sync_with_result(snap.id)
    deleted = catalogue.delete_with_result(edited.snapshot)

    reported = [result.backup_path for result in (edited, synced, deleted)]
    if enabled:
        listed = catalogue.list_backups(backups)
        assert len(set(reported)) == len(listed) == 3
        assert {entry.path for entry in listed} == set(reported)
        assert all(entry.backup_type is BackupType.SNAPSHOT_DIRECTORY for entry in listed)
    else:
        assert reported == [None, None, None]
        assert catalogue.get_backup_count() == 0
    assert catalogue.get_by_id(snap.id) is None


@pytest.mark.parametrize("use_catalogue", [False, True], ids=["manager", "catalogue"])
def test_delete_applies_the_backup_policy_of_its_entry_point(snapshot_workspace: Path, use_catalogue: bool) -> None:
    """Verify which entry point requests a backup and when it becomes visible."""
    backups = snapshot_workspace / "backups"
    settings = SnapshotSettings(backup_path=backups, backup_pre_delete=True)
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", settings)
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[])
    messages = []

    def observe_removal(message: str) -> None:
        """Observe that the archive decision has been applied before removal starts."""
        messages.append(message)
        assert catalogue.exists(snapshot.id)
        assert catalogue.get_backup_count() == int(use_catalogue)

    if use_catalogue:
        result = catalogue.delete_with_result(snapshot, message_callback=observe_removal)
        assert result.backup_path is not None
        assert result.backup_path.is_file()
    else:
        manager = SnapshotManager(snapshot, catalogue.path_catalogue, settings)
        assert manager.delete(message_callback=observe_removal) is None
        assert not backups.exists()

    assert messages
    assert catalogue.get_by_id(snapshot.id) is None


def test_removal_reports_its_backup_and_skips_when_nothing_is_installed(snapshot_workspace: Path) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    backups = snapshot_workspace / "backups"
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings(backup_path=backups))
    snap = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    assert catalogue.remove_installed_copies_with_result(snap.id).backup_path is None
    assert source.is_dir()

    catalogue.install(snap)
    (source / "local.txt").write_text("local", encoding="utf-8")
    result = catalogue.remove_installed_copies_with_result(snap.id)
    assert result.backup_path is not None
    assert catalogue.list_backups(backups)[0].path == result.backup_path
    assert not source.exists()
    assert catalogue.remove_installed_copies_with_result(snap.id).backup_path is None
    assert catalogue.get_backup_count() == 1


@pytest.mark.parametrize("change_after_backup", [False, True])
def test_merge_backup_uses_real_local_spelling(snapshot_workspace: Path, monkeypatch: pytest.MonkeyPatch, change_after_backup: bool) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    captured = source / "Settings.txt"
    captured.write_text("captured", encoding="utf-8")
    local = source / "settings.txt"
    if not local.exists():
        pytest.skip("Requires a case-insensitive volume")

    catalogue = SnapshotCatalogue(
        snapshot_workspace / "catalogue",
        SnapshotSettings(backup_path=snapshot_workspace / "backups", backup_pre_install=True),
    )
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    captured.unlink()
    local.write_text("before merge", encoding="utf-8")
    assert [file.name for file in source.iterdir()] == ["settings.txt"]

    if change_after_backup:
        create_backup = SnapshotArchiveService.create_backup_for_existing_associations

        def write_late(self, *args, **kwargs):
            archive = create_backup(self, *args, **kwargs)
            local.write_text("changed after backup", encoding="utf-8")
            return archive

        monkeypatch.setattr(SnapshotArchiveService, "create_backup_for_existing_associations", write_late)
        with pytest.raises(SourceChangedError, match="changed after backup"):
            catalogue.install_with_result(snapshot, clear_destination=False)
        [retained_copy] = RetainedOriginalRegistry.for_catalogue(catalogue.path_catalogue, catalogue.settings).active_paths()
        assert retained_copy.parent == source
        assert retained_copy.name.startswith("Settings.txt_bck_")
        assert {file for file in source.iterdir()} == {local, retained_copy}
        assert retained_copy.read_text(encoding="utf-8") == "captured"
        assert local.read_text(encoding="utf-8") == "changed after backup"
    else:
        result = catalogue.install_with_result(snapshot, clear_destination=False)
        source_names = {file.name for file in source.iterdir()}
        retained = RetainedOriginalRegistry.for_catalogue(catalogue.path_catalogue, catalogue.settings).active_paths()
        assert "Settings.txt" in source_names
        assert len(source_names) == 2
        assert {path.name for path in retained} == source_names - {"Settings.txt"}
        assert captured.read_text(encoding="utf-8") == "captured"
        assert result.backup_path is not None
        with ZipFile(result.backup_path) as archive:
            member = f"{snapshot.directories[0].directory_name}/settings.txt"
            assert archive.read(member) == b"before merge"


def test_merge_retains_originals_without_syncing_or_backing_them_up(snapshot_workspace: Path) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    (source / "settings.txt").write_text("captured", encoding="utf-8")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    (source / "settings.txt").write_text("old", encoding="utf-8")
    catalogue.settings.backup_path = snapshot_workspace / "backups"
    catalogue.settings.backup_pre_install = True

    registry = RetainedOriginalRegistry.for_catalogue(catalogue.path_catalogue, catalogue.settings)
    expected_manifest = {".", "settings.txt"}
    for _cycle in range(5):
        result = catalogue.install_with_result(snapshot, clear_destination=False)
        retained = registry.active_paths()
        assert len(retained) == 1
        assert all(path.parent == source for path in retained)

        if _cycle == 0:
            assert result.backup_path is not None
            with ZipFile(result.backup_path) as archive:
                member_parts = {Path(name).name for name in archive.namelist()}
            assert not {path.name for path in retained} & member_parts
        else:
            assert result.backup_path is None

        if _cycle == 0:
            captured_after_install = catalogue.create_snapshot(snap_id="captured-after-install", name="Captured after install", directory_paths=[source])
            assert set(captured_after_install.directories[0].integrity_manifest) == expected_manifest

        catalogue.sync_with_result(snapshot.id)
        snapshot = catalogue.get_by_id(snapshot.id)
        assert snapshot is not None
        assert set(snapshot.directories[0].integrity_manifest) == expected_manifest

    assert len(list(source.iterdir())) == 2
    assert not list(catalogue.path_catalogue.rglob("journal.json"))


def test_merge_sync_excludes_registered_originals_but_keeps_similar_user_names(snapshot_workspace: Path) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    (source / "settings.txt").write_text("captured", encoding="utf-8")
    (source / "assets").mkdir()
    (source / "assets" / "new.txt").write_text("captured asset", encoding="utf-8")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    (source / "settings.txt").write_text("old", encoding="utf-8")
    (source / "assets" / "old.txt").write_text("old asset", encoding="utf-8")
    (source / "manual_bck_notes.txt").write_text("keep", encoding="utf-8")

    catalogue.install(snapshot, clear_destination=False)

    source_names = {item.name for item in source.iterdir()}
    assert {"settings.txt", "assets", "manual_bck_notes.txt"} <= source_names
    backup_names = source_names - {"settings.txt", "assets", "manual_bck_notes.txt"}
    assert len(backup_names) == 2
    assert all("_bck_" in name for name in backup_names)
    assert (source / "manual_bck_notes.txt").read_text(encoding="utf-8") == "keep"
    retained = RetainedOriginalRegistry.for_catalogue(catalogue.path_catalogue, catalogue.settings).active_paths()
    assert {path.name for path in retained} == backup_names
    assert not list(catalogue.path_catalogue.rglob("journal.json"))

    catalogue.sync_with_result(snapshot.id)
    updated = catalogue.get_by_id(snapshot.id)
    assert updated is not None
    expected_manifest = {".", "settings.txt", "assets", "assets/new.txt", "manual_bck_notes.txt"}
    assert set(updated.directories[0].integrity_manifest) == expected_manifest


def test_retained_originals_are_excluded_across_catalogues(snapshot_workspace: Path) -> None:
    source = snapshot_workspace / "source"
    source.mkdir()
    (source / "a").write_text("snapshot", encoding="utf-8")
    catalogue_a = SnapshotCatalogue(snapshot_workspace / "catalogue-a", SnapshotSettings())
    snapshot_a = catalogue_a.create_snapshot(snap_id="snapshot-a", name="A", directory_paths=[source])

    (source / "a").write_text("local edit", encoding="utf-8")
    catalogue_a.install(snapshot_a, clear_destination=False)
    registry_a = RetainedOriginalRegistry.for_catalogue(catalogue_a.path_catalogue, catalogue_a.settings)
    assert len(registry_a.active_paths()) == 1

    catalogue_b = SnapshotCatalogue(snapshot_workspace / "catalogue-b", SnapshotSettings())
    snapshot_b = catalogue_b.create_snapshot(snap_id="snapshot-b", name="B", directory_paths=[source])
    expected_manifest = {".", "a"}
    assert set(snapshot_b.directories[0].integrity_manifest) == expected_manifest

    for cycle in range(5):
        (source / "a").write_text(f"local edit {cycle}", encoding="utf-8")
        if cycle % 2:
            catalogue_a.install(snapshot_a, clear_destination=False)
        else:
            catalogue_b.install(snapshot_b, clear_destination=False)

        catalogue_a.sync_with_result(snapshot_a.id)
        catalogue_b.sync_with_result(snapshot_b.id)
        updated_a = catalogue_a.get_by_id(snapshot_a.id)
        updated_b = catalogue_b.get_by_id(snapshot_b.id)
        assert updated_a is not None and updated_b is not None
        assert set(updated_a.directories[0].integrity_manifest) == expected_manifest
        assert set(updated_b.directories[0].integrity_manifest) == expected_manifest
        assert len(registry_a.paths_below((source,))) == cycle + 2

    assert len(list(source.iterdir())) == 1 + 1 + 5
