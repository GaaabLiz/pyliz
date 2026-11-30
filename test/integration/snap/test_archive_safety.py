"""Reject unsafe archive inputs before replacing or publishing snapshot data."""

import json
import os
import shutil
import stat
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from pylizlib.core.os.snap import BackupType, SequentialFileCopyStrategy, SnapDirAssociation, Snapshot, SnapshotCatalogue, SnapshotIntegrityError, SnapshotManager, SnapshotSerializer, SnapshotSettings
from pylizlib.core.os.snap.operations.backup import service as backups
from pylizlib.core.os.snap.storage.install_registry import InstalledCopy, InstalledCopyRegistry


def _captured_snapshot(workspace: Path):
    """Create an isolated, fully manifested snapshot and its SD backup."""
    source = workspace / "source"
    (source / "empty").mkdir(parents=True)
    (source / "payload").write_bytes(b"capture")
    settings = SnapshotSettings()
    catalogue = SnapshotCatalogue(workspace / "catalogue", settings)
    snapshot = Snapshot("captured", "captured snapshot", "", directories=[SnapDirAssociation(0, str(source), "folder")])
    catalogue.add(snapshot)
    manager = SnapshotManager(snapshot, catalogue.path_catalogue, settings)
    archive = manager.create_backup(workspace / "exports", "original", BackupType.SNAPSHOT_DIRECTORY)
    return catalogue, snapshot, manager, archive


@pytest.mark.parametrize("damage", ["changed_file", "missing_association"])
def test_pre_delete_backup_refuses_unrestorable_content(snapshot_workspace: Path, damage: str) -> None:
    catalogue, snapshot, manager, _ = _captured_snapshot(snapshot_workspace)
    catalogue.settings.backup_path = snapshot_workspace / "automatic-backups"
    catalogue.settings.backup_pre_delete = True
    association_root = manager.path_snapshot / snapshot.directories[0].directory_name
    if damage == "changed_file":
        (association_root / "payload").write_bytes(b"changed")
        expected_error = SnapshotIntegrityError
    else:
        association_root.rename(association_root.with_name("moved"))
        expected_error = FileNotFoundError

    with pytest.raises(expected_error):
        catalogue.delete_with_result(snapshot)

    assert catalogue.exists(snapshot.id)
    assert (manager.path_snapshot / catalogue.settings.json_filename).is_file()
    assert list(catalogue.settings.backup_path.iterdir()) == []


@pytest.mark.parametrize("entry_point", ["import_snapshot", "import_catalogue", "restore_backup"])
@pytest.mark.parametrize(
    "transaction_name",
    [
        ".pyliz_transactions",
        ".PYLIZ_TRANSACTIONS",
        ".pyliz_transactions. ",
        ".pyliz_snapshot.lock",
        ".PYLIZ_SNAPSHOT.LOCK",
        ".pyliz_snapshot.lock. ",
        ".pyliz_catalogue.lock",
        ".PYLIZ_CATALOGUE.LOCK. ",
    ],
)
def test_archive_journals_are_rejected_before_publication(snapshot_workspace: Path, entry_point: str, transaction_name: str) -> None:
    """Incoming recovery instructions or lock replacements never reach the locally trusted store."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    existing = Snapshot("existing", "original metadata", "")
    catalogue.add(existing)
    metadata_path = catalogue.path_catalogue / existing.id / catalogue.settings.json_filename
    original_metadata = metadata_path.read_bytes()
    victim = snapshot_workspace / "unrelated"
    victim.mkdir()
    sentinel = victim / "important"
    sentinel.write_bytes(b"must survive importing and looking up an archive")
    snapshot_id = existing.id if entry_point == "restore_backup" else "incoming"
    incoming = Snapshot(snapshot_id, "archive metadata", "")
    metadata_source = snapshot_workspace / "metadata.json"
    SnapshotSerializer.to_json(incoming, metadata_source)
    journal = {
        "version": 1,
        "scope_root": (catalogue.path_catalogue / snapshot_id).as_posix(),
        "operation": "restore_associations_manifest",
        "state": "prepared",
        "payload": {
            "entries": [
                {
                    "folder_id": "unrelated-to-the-imported-snapshot",
                    "stage": str(snapshot_workspace / "unrelated_staging_test"),
                    "destination": str(victim),
                    "backup": str(snapshot_workspace / "unrelated_bck_test"),
                    "had_original": False,
                }
            ]
        },
    }
    prefix = f"{snapshot_id}/" if entry_point == "import_catalogue" else ""
    archive = snapshot_workspace / "incoming.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.write(metadata_source, prefix + catalogue.settings.json_filename)
        output.writestr(f"{prefix}{transaction_name}/injected/journal.json", json.dumps(journal))

    invalid_windows_name = os.name == "nt" and transaction_name != transaction_name.rstrip(" .")
    error = "cannot be extracted as named on Windows" if invalid_windows_name else "[Tt]ransaction"
    with pytest.raises(ValueError, match=error):
        getattr(catalogue, entry_point)(archive)

    assert [(snapshot.id, snapshot.name) for snapshot in catalogue.get_all()] == [(existing.id, existing.name)]
    assert metadata_path.read_bytes() == original_metadata
    assert sentinel.read_bytes() == b"must survive importing and looking up an archive"
    assert not list(catalogue.path_catalogue.rglob("journal.json"))


def test_catalogue_import_preflights_all_entries_before_publishing(snapshot_workspace: Path) -> None:
    """An unsafe second entry must leave even the first valid entry unpublished."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    archive = snapshot_workspace / "catalogue.zip"
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("first/snapshot.json", '{"id": "first"}')
        output.writestr("second/snapshot.json", '{"id": "second"}')
        output.writestr("second/.pyliz_transactions/injected/journal.json", "{}")
    with pytest.raises(ValueError, match="transaction"):
        catalogue.import_catalogue(archive)
    assert not (catalogue.path_catalogue / "first").exists()
    assert not (catalogue.path_catalogue / "second").exists()


@pytest.mark.parametrize("entry_point", ["import_snapshot", "import_catalogue", "restore_backup"])
def test_nested_user_journal_names_remain_ordinary_snapshot_content(snapshot_workspace: Path, entry_point: str) -> None:
    """The reserved-root policy does not discard user files inside associations."""
    source = snapshot_workspace / "source"
    user_data = source / ".pyliz_transactions" / "journal.json"
    user_data.parent.mkdir(parents=True)
    user_data.write_bytes(b"ordinary data, never a recovery instruction")
    settings = SnapshotSettings()
    snapshot = Snapshot("nested-data", "nested user data", "", directories=[SnapDirAssociation(0, str(source), "folder")])
    original = SnapshotCatalogue(snapshot_workspace / "original", settings)
    original.add(snapshot)
    exports = snapshot_workspace / "exports"
    if entry_point == "import_catalogue":
        archive = original.export_catalogue(exports)
    else:
        archive = SnapshotManager(snapshot, original.path_catalogue, settings).create_backup(exports, "data", BackupType.SNAPSHOT_DIRECTORY)
    assert archive is not None
    imported = SnapshotCatalogue(snapshot_workspace / "imported", SnapshotSettings())
    getattr(imported, entry_point)(archive)
    loaded = imported.get_by_id(snapshot.id)
    assert loaded is not None
    captured = imported.path_catalogue / loaded.id / loaded.directories[0].directory_name / ".pyliz_transactions" / "journal.json"
    assert captured.read_bytes() == user_data.read_bytes()


@pytest.mark.parametrize("target_exists", [False, True])
@pytest.mark.parametrize("damage", ["association", "file", "changed-file", "extra-file", "file-is-directory", "empty-directory"])
def test_sd_restore_validates_content_before_replacing_any_snapshot(snapshot_workspace: Path, target_exists: bool, damage: str) -> None:
    """CRC-valid archives with missing or mismatched contents never replace good data."""
    catalogue, snapshot, manager, original = _captured_snapshot(snapshot_workspace)
    association_name = snapshot.directories[0].directory_name
    broken = snapshot_workspace / "broken.zip"
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(broken, "w") as output:
        for member in source.infolist():
            if damage == "association" and (member.filename.rstrip("/") == association_name or member.filename.startswith(association_name + "/")):
                continue
            if damage in {"file", "file-is-directory"} and member.filename == f"{association_name}/payload":
                continue
            if damage == "empty-directory" and member.filename == f"{association_name}/empty/":
                continue
            content = b"changed" if damage == "changed-file" and member.filename == f"{association_name}/payload" else source.read(member)
            output.writestr(member, content)
        if damage == "extra-file":
            output.writestr(f"{association_name}/extra", b"unexpected")
        if damage == "file-is-directory":
            output.writestr(f"{association_name}/payload/", b"")
    if not target_exists:
        catalogue.delete(snapshot)
    else:
        (manager.path_snapshot / "preserve-previous").write_bytes(b"unique previous data")
    before = {path.relative_to(manager.path_snapshot): path.read_bytes() for path in manager.path_snapshot.rglob("*") if path.is_file()}
    with zipfile.ZipFile(broken) as archive:
        assert archive.testzip() is None

    with pytest.raises(OSError) as error:
        catalogue.restore_backup(broken)
    assert isinstance(error.value.__cause__, FileNotFoundError if damage == "association" else SnapshotIntegrityError)
    assert {path.relative_to(manager.path_snapshot): path.read_bytes() for path in manager.path_snapshot.rglob("*") if path.is_file()} == before
    assert manager.path_snapshot.exists() is target_exists
    assert not list(catalogue.path_catalogue.rglob("journal.json"))


@pytest.mark.parametrize("allow_unverified", [False, True])
def test_sd_restore_retains_explicit_legacy_integrity_policy(snapshot_workspace: Path, allow_unverified: bool) -> None:
    """Restoring legacy data retains unknown integrity; install still applies its own opt-in."""
    catalogue, snapshot, manager, original = _captured_snapshot(snapshot_workspace)
    catalogue.settings.allow_unverified_legacy_snapshots = allow_unverified
    legacy = snapshot_workspace / "legacy.zip"
    with zipfile.ZipFile(original) as source, zipfile.ZipFile(legacy, "w") as output:
        for member in source.infolist():
            content = source.read(member)
            if member.filename == catalogue.settings.json_filename:
                data = json.loads(content)
                for association in data["directories"]:
                    association.pop("integrity_manifest", None)
                content = json.dumps(data).encode()
            output.writestr(member, content)
    catalogue.restore_backup(legacy)
    loaded = catalogue.get_by_id(snapshot.id)
    assert loaded is not None
    assert loaded.directories[0].integrity_manifest is None
    assert (manager.path_snapshot / loaded.directories[0].directory_name / "payload").read_bytes() == b"capture"


def test_sd_restore_verifies_the_copied_tree_instead_of_only_the_archive(snapshot_workspace: Path) -> None:
    """A copy fault after valid extraction cannot replace the existing good snapshot."""
    catalogue, snapshot, manager, archive = _captured_snapshot(snapshot_workspace)
    association_name = snapshot.directories[0].directory_name
    before_json = manager.path_snapshot_json.read_bytes()

    class CorruptingStrategy(SequentialFileCopyStrategy):
        """Simulate a copy backend returning changed bytes despite success."""

        def copy_directory(self, source, destination, *args, **kwargs):
            """Change a completed staging file, retaining a valid copied JSON manifest."""
            copied = super().copy_directory(source, destination, *args, **kwargs)
            (copied / association_name / "payload").write_bytes(b"changed")
            return copied

    catalogue.settings.copy_strategy = CorruptingStrategy()
    with pytest.raises(OSError) as error:
        catalogue.restore_backup(archive)
    assert isinstance(error.value.__cause__, SnapshotIntegrityError)
    assert manager.path_snapshot_json.read_bytes() == before_json
    assert (manager.path_snapshot / association_name / "payload").read_bytes() == b"capture"


@pytest.mark.parametrize("batch", [False, True])
def test_import_migrates_legacy_storage_name_and_manifest(snapshot_workspace: Path, batch: bool):
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings(allow_unverified_legacy_snapshots=True))
    original_path = snapshot_workspace / "original-missing" / "data"
    metadata = {
        "id": "legacy",
        "name": "Legacy",
        "desc": "",
        "directories": [{"folder_id": "stable-id", "index": 1, "original_path": str(original_path)}],
    }
    archive_path = snapshot_workspace / "legacy.zip"
    prefix = "legacy/" if batch else ""
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(f"{prefix}snapshot.json", json.dumps(metadata))
        archive.writestr(f"{prefix}1-data/settings.txt", b"legacy content")
    original_archive = archive_path.read_bytes()

    (catalogue.import_catalogue if batch else catalogue.import_snapshot)(archive_path)

    stored_metadata = json.loads((catalogue.path_catalogue / "legacy" / "snapshot.json").read_text())
    (association,) = stored_metadata["directories"]
    assert association["folder_id"] == "stable-id"
    assert association["storage_name"] == "1-data"
    assert association["integrity_manifest"]["settings.txt"]["size"] == len(b"legacy content")
    assert archive_path.read_bytes() == original_archive

    catalogue.settings.allow_unverified_legacy_snapshots = False
    snapshot = catalogue.get_by_id("legacy")
    assert snapshot is not None
    catalogue.install(snapshot)
    assert (original_path / "settings.txt").read_bytes() == b"legacy content"


@pytest.mark.parametrize("batch", [False, True], ids=["snapshot", "catalogue"])
def test_import_resets_install_history_before_staging(snapshot_workspace: Path, batch: bool) -> None:
    """Both import entry points reset stale installation records before staging."""
    source_catalogue, snapshot, _, archive = _captured_snapshot(snapshot_workspace)
    if batch:
        archive = source_catalogue.export_catalogue(snapshot_workspace / "exports")
        assert archive is not None

    receiver = SnapshotCatalogue(snapshot_workspace / "receiver", SnapshotSettings())
    former_destination = snapshot_workspace / "previously-installed"
    former_destination.mkdir()
    previous_file = former_destination / "payload"
    previous_file.write_bytes(b"previous installation")
    registry = InstalledCopyRegistry(receiver.path_catalogue)
    registry.set(snapshot.id, [InstalledCopy(snapshot.directories[0].folder_id, former_destination)])

    class FailDuringStaging(SequentialFileCopyStrategy):
        def copy_directory(self, *args, **kwargs):
            assert registry.get(snapshot.id) == []
            raise OSError("import staging failed")

    receiver.settings.copy_strategy = FailDuringStaging()
    if batch:
        report = receiver.import_catalogue_with_report(archive)
        assert report.imported == []
        assert report.skipped == []
        assert report.failed == {snapshot.id: "import staging failed"}
    else:
        with pytest.raises(OSError, match="import staging failed"):
            receiver.import_snapshot(archive)

    assert registry.get(snapshot.id) == []
    assert not (receiver.path_catalogue / snapshot.folder_name).exists()
    assert previous_file.read_bytes() == b"previous installation"


def test_catalogue_import_reports_each_snapshot_outcome(snapshot_workspace: Path) -> None:
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings(allow_unverified_legacy_snapshots=True))
    source = snapshot_workspace / "source"
    source.mkdir()
    catalogue.create_snapshot(snap_id="existing", name="Existing", directory_paths=[source])
    archive_path = snapshot_workspace / "partial.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for snap_id in ("valid", "existing", "incomplete"):
            metadata = {
                "id": snap_id,
                "name": snap_id,
                "desc": "",
                "directories": [{"folder_id": "stable-id", "index": 1, "original_path": str(source)}],
            }
            archive.writestr(f"{snap_id}/snapshot.json", json.dumps(metadata))
            if snap_id != "incomplete":
                archive.writestr(f"{snap_id}/1-source/captured.txt", b"archive contents")

    report = catalogue.import_catalogue_with_report(archive_path)
    assert report.imported == ["valid"]
    assert report.skipped == ["existing"]
    assert set(report.failed) == {"incomplete"}
    assert report.failed["incomplete"]
    assert {snap.id for snap in catalogue.get_all()} == {"valid", "existing"}
    assert catalogue.import_catalogue(archive_path) is None


@pytest.mark.skipif(os.name != "posix", reason="Unix executable bits require POSIX permissions")
def test_sd_restore_preserves_executable_file_permissions(snapshot_workspace: Path) -> None:
    source = snapshot_workspace / "scripts"
    source.mkdir()
    script = source / "launch.sh"
    script.write_bytes(b"#!/bin/sh\n")
    script.chmod(0o755)
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="scripts", name="Scripts", directory_paths=[source])
    exports = snapshot_workspace / "exports"
    catalogue.export_snapshot(snapshot.id, exports)
    (archive,) = exports.glob("*.zip")
    member = f"{snapshot.directories[0].directory_name}/launch.sh"
    with zipfile.ZipFile(archive) as exported:
        assert (exported.getinfo(member).external_attr >> 16) & 0o777 == 0o755

    catalogue.delete(snapshot)
    catalogue.restore_backup(archive)

    restored = catalogue.path_catalogue / snapshot.id / member
    assert stat.S_IMODE(restored.stat().st_mode) & 0o111 == 0o111


@pytest.mark.parametrize("allow_legacy", [False, True])
def test_catalogue_import_checks_modern_manifests_independently_of_legacy_migration(snapshot_workspace: Path, allow_legacy: bool) -> None:
    source_catalogue, snapshot, _, _ = _captured_snapshot(snapshot_workspace)
    source = snapshot_workspace / "source"
    source_catalogue.create_snapshot(snap_id="valid", name="Valid", directory_paths=[source])
    exports = snapshot_workspace / "exports"
    source_catalogue.export_catalogue(exports, file_name="catalogue.zip")
    archive_path = snapshot_workspace / "altered.zip"
    altered_member = f"{snapshot.id}/{snapshot.directories[0].directory_name}/payload"
    with zipfile.ZipFile(exports / "catalogue.zip") as exported, zipfile.ZipFile(archive_path, "w") as altered:
        for member in exported.infolist():
            content = b"changed" if member.filename == altered_member else exported.read(member)
            altered.writestr(member, content)
        legacy_metadata = {
            "id": "legacy",
            "name": "Legacy",
            "desc": "",
            "directories": [{"folder_id": "stable-id", "index": 1, "original_path": str(source)}],
        }
        altered.writestr("legacy/snapshot.json", json.dumps(legacy_metadata))
        altered.writestr("legacy/1-source/file.txt", b"legacy contents")

    target = SnapshotCatalogue(snapshot_workspace / "imported", SnapshotSettings(allow_unverified_legacy_snapshots=allow_legacy))
    report = target.import_catalogue_with_report(archive_path)

    assert set(report.imported) == {"valid", "legacy"}
    assert set(report.failed) == {snapshot.id}
    assert not (target.path_catalogue / snapshot.id).exists()
    legacy = target.get_by_id("legacy")
    assert legacy is not None
    assert (legacy.directories[0].integrity_manifest is not None) == allow_legacy


@pytest.mark.parametrize("location", ["equal", "contains", "inside"])
def test_backup_path_cannot_be_associated_to_new_or_existing_snapshots(snapshot_workspace: Path, location: str) -> None:
    backups = snapshot_workspace / "project" / "backups"
    backups.mkdir(parents=True)
    child = backups / "subfolder"
    child.mkdir()
    source = {"equal": backups, "contains": backups.parent, "inside": child}[location]
    valid = snapshot_workspace / "valid"
    valid.mkdir()
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings(backup_path=backups))

    with pytest.raises(ValueError, match="overlaps the backup directory"):
        catalogue.create_snapshot(snap_id="blocked", name="Blocked", directory_paths=[source])
    assert not catalogue.exists("blocked")

    initial = catalogue.create_snapshot(snap_id="safe", name="Safe", directory_paths=[valid])
    with pytest.raises(ValueError, match="overlaps the backup directory"):
        catalogue.update_snapshot(initial.id, directory_paths=[valid, source])
    assert catalogue.get_by_id(initial.id).directories == initial.directories


@pytest.mark.parametrize("archive_location", ["inside-configured-backups", "outside-configured-backups", "outside-destination"])
def test_ad_restore_refuses_to_replace_a_tree_containing_backup_storage(snapshot_workspace: Path, archive_location: str) -> None:
    catalogue, snapshot, manager, _ = _captured_snapshot(snapshot_workspace)
    target = Path(snapshot.directories[0].original_path)
    archive = manager.create_backup(snapshot_workspace / "exports", "current", BackupType.ASSOCIATED_DIRECTORIES)
    (target / "payload").write_bytes(b"live")
    local_backups = target / "backups"
    local_backups.mkdir()
    configured = snapshot_workspace / "other-backups" if archive_location == "outside-configured-backups" else local_backups
    catalogue.settings.backup_path = configured
    archive_to_restore = archive if archive_location == "outside-destination" else local_backups / "first.zip"
    if archive_to_restore != archive:
        shutil.copyfile(archive, archive_to_restore)
    second_archive = local_backups / "second.zip"
    shutil.copyfile(archive, second_archive)

    with pytest.raises(ValueError, match="overlaps the backup directory|contains the backup archive"):
        catalogue.restore_backup_with_mapping(archive_to_restore, {snapshot.directories[0].folder_id: target})

    assert (target / "payload").read_bytes() == b"live"
    assert archive_to_restore.read_bytes() == second_archive.read_bytes() == archive.read_bytes()


def test_ad_restore_allocates_space_for_each_mapped_destination(snapshot_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Choose extraction space and count staging bytes using the remapped paths."""
    first_source, second_source = (snapshot_workspace / name for name in ("first-source", "second-source"))
    first_parent, second_parent = (snapshot_workspace / name for name in ("first-parent", "second-parent"))
    contents = (b"first capture", b"second captured payload")
    for source, content in zip((first_source, second_source), contents, strict=True):
        source.mkdir()
        (source / "payload").write_bytes(content)
    first_parent.mkdir()
    second_parent.mkdir()

    settings = SnapshotSettings()
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", settings)
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[first_source, second_source])
    archive = SnapshotManager(snapshot, catalogue.path_catalogue, settings).create_backup(snapshot_workspace / "backups", "preinstall", BackupType.ASSOCIATED_DIRECTORIES)
    destinations = [first_parent / "restored", second_parent / "restored"]
    mapping = {association.folder_id: target for association, target in zip(snapshot.directories, destinations, strict=True)}
    disk_usage = shutil.disk_usage

    def available_space(path):
        usage = disk_usage(path)
        available = {first_parent: 100_000_000, second_parent: 200_000_000}
        return usage._replace(free=available.get(Path(path), usage.free))

    monkeypatch.setattr(shutil, "disk_usage", available_space)
    with patch.object(backups, "extract_zip", wraps=backups.extract_zip) as extract:
        catalogue.restore_backup_with_mapping(archive, mapping)

    extract.assert_called_once()
    assert extract.call_args.args[1].parent == second_parent
    assert extract.call_args.kwargs["additional_space_requirements"] == [(first_parent, len(contents[0])), (second_parent, len(contents[1]))]
    assert tuple((target / "payload").read_bytes() for target in destinations) == contents


def test_sd_restore_refuses_to_replace_the_tree_containing_its_input(snapshot_workspace: Path) -> None:
    catalogue, snapshot, manager, archive = _captured_snapshot(snapshot_workspace)
    moved_archive = manager.path_snapshot / "input.zip"
    shutil.copyfile(archive, moved_archive)
    preserved = manager.path_snapshot / "preserve.txt"
    preserved.write_bytes(b"live")

    with pytest.raises(ValueError, match="contains the backup archive"):
        catalogue.restore_backup(moved_archive)

    assert moved_archive.read_bytes() == archive.read_bytes()
    assert preserved.read_bytes() == b"live"


def test_import_refuses_an_association_overlapping_the_receiving_catalogue_backups(snapshot_workspace: Path) -> None:
    catalogue, snapshot, _, archive = _captured_snapshot(snapshot_workspace)
    source = Path(snapshot.directories[0].original_path)
    target = SnapshotCatalogue(
        snapshot_workspace / "imported",
        SnapshotSettings(backup_path=source / "backups"),
    )

    with pytest.raises(ValueError, match="overlaps the backup directory"):
        target.import_snapshot(archive)

    assert not target.exists(snapshot.id)
    assert catalogue.exists(snapshot.id)


@pytest.mark.parametrize("damage", ["before_export", "during_write"])
def test_catalogue_export_preserves_recoverable_zip_when_snapshot_changes(snapshot_workspace: Path, monkeypatch, damage: str) -> None:
    """Check the actual ZIP contents before replacing a restorable catalogue export."""
    catalogue, snapshot, manager, _ = _captured_snapshot(snapshot_workspace)
    second_source = snapshot_workspace / "second"
    second_source.mkdir()
    catalogue.create_snapshot(snap_id="second", name="Second", directory_paths=[second_source])
    exports = snapshot_workspace / "catalogue_exports"
    archive = catalogue.export_catalogue(exports)
    original_bytes = archive.read_bytes()
    stored_file = manager.path_snapshot / snapshot.directories[0].directory_name / "payload"

    if damage == "before_export":
        stored_file.write_bytes(b"changed")
    else:
        original_write = zipfile.ZipFile.write

        def write_after_change(self, filename, *args, **kwargs):
            if Path(filename) == stored_file:
                stored_file.write_bytes(b"changed")
            return original_write(self, filename, *args, **kwargs)

        monkeypatch.setattr(zipfile.ZipFile, "write", write_after_change)

    with pytest.raises(SnapshotIntegrityError):
        catalogue.export_catalogue(exports)
    assert list(exports.iterdir()) == [archive]
    assert archive.read_bytes() == original_bytes

    recovered = SnapshotCatalogue(snapshot_workspace / "recovered", SnapshotSettings())
    report = recovered.import_catalogue_with_report(archive)
    assert set(report.imported) == {snapshot.id, "second"}
    assert not report.failed
    restored_file = recovered.path_catalogue / snapshot.id / snapshot.directories[0].directory_name / "payload"
    assert restored_file.read_bytes() == b"capture"


def test_restore_name_collision_keeps_the_live_snapshot(snapshot_workspace: Path) -> None:
    probe = snapshot_workspace / "CaseProbe"
    probe.touch()
    if not (snapshot_workspace / "caseprobe").exists():
        pytest.skip("requires a case-insensitive destination")
    catalogue, snapshot, manager, archive = _captured_snapshot(snapshot_workspace)
    (manager.path_snapshot / "keep").write_text("live data")
    root = snapshot.directories[0].directory_name
    with zipfile.ZipFile(archive, "a") as output:
        output.writestr(f"{root}/Doc.txt", "first")
        output.writestr(f"{root}/doc.txt", "second")

    with pytest.raises(ValueError, match="collides"):
        catalogue.restore_backup(archive)
    assert (manager.path_snapshot / "keep").read_text() == "live data"


@pytest.mark.parametrize("damage", ["invalid_json", "wrong_id", "missing_json"])
def test_catalogue_export_preserves_complete_zip_when_metadata_is_unreadable(snapshot_workspace: Path, damage: str) -> None:
    """Require all snapshot directories to contribute to a complete catalogue export."""
    catalogue, snapshot, manager, _ = _captured_snapshot(snapshot_workspace)
    catalogue.create_snapshot(snap_id="second", name="Second", directory_paths=[])
    exports = snapshot_workspace / "catalogue_exports"
    archive = catalogue.export_catalogue(exports)
    previous = archive.read_bytes()
    metadata = manager.path_snapshot / catalogue.settings.json_filename
    if damage == "invalid_json":
        metadata.write_text("{", encoding="utf-8")
    elif damage == "wrong_id":
        data = json.loads(metadata.read_text(encoding="utf-8"))
        data["id"] = "wrong-id"
        metadata.write_text(json.dumps(data), encoding="utf-8")
    else:
        metadata.unlink()

    assert [entry.id for entry in catalogue.get_all()] == ["second"]
    with pytest.raises((FileNotFoundError, ValueError), match=snapshot.id):
        catalogue.export_catalogue(exports)
    assert list(exports.iterdir()) == [archive]
    assert archive.read_bytes() == previous
    recovered = SnapshotCatalogue(snapshot_workspace / "recovered", SnapshotSettings())
    report = recovered.import_catalogue_with_report(archive)
    assert set(report.imported) == {snapshot.id, "second"}
    assert not report.failed
