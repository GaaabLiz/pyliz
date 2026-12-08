from pathlib import Path
from zipfile import ZipFile

import pytest

from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotSettings


def test_each_client_has_separate_paths_and_exports_exclude_them(snapshot_workspace):
    root = snapshot_workspace
    source = root / "source"
    source.mkdir()
    (source / "file.txt").write_text("stored")
    share = root / "share"
    a = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-a"))
    b = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-b"))
    snapshot = a.create_snapshot(snap_id="example", name="Example", directory_paths=[source])
    folder_id = snapshot.directories[0].folder_id
    assert a.get_client_paths(snapshot.id) == {folder_id: source}
    target_a = root / "target-a"
    target_b = root / "target-b"
    a.set_client_paths(snapshot.id, {folder_id: target_a})
    assert b.get_client_paths(snapshot.id) == {}
    b.set_client_paths(snapshot.id, {folder_id: target_b})
    assert a.get_client_paths(snapshot.id) == {folder_id: target_a}
    assert b.get_client_paths(snapshot.id) == {folder_id: target_b}
    assert Path(a.get_by_id(snapshot.id).directories[0].original_path) == source
    with pytest.raises(ValueError):
        b.set_client_paths(snapshot.id, {folder_id: share / "unsafe"})

    archive = root / "export.zip"
    a.export_catalogue(root, archive.name)
    with ZipFile(archive) as exported:
        assert all(".pyliz_client_paths" not in name for name in exported.namelist())


def test_mapped_install_never_uses_origin_and_rechecks_confirmation(snapshot_workspace):
    import platform

    from pylizlib.core.os.snap.serializer import SnapshotSerializer

    root = snapshot_workspace
    source = root / "origin"
    source.mkdir()
    (source / "file.txt").write_text("captured")
    backups = root / "backups"
    share = root / "share"
    a = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-a"))
    b = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-b", backup_path=backups, backup_pre_install=True))
    snapshot = a.create_snapshot(snap_id="example", name="Example", directory_paths=[source])
    SnapshotSerializer.update_field(share / snapshot.id / "snapshot.json", "os_created", "Windows" if platform.system() != "Windows" else "Darwin")
    with pytest.raises(ValueError, match="Configure local paths"):
        b.get_installation_plan(snapshot.id, clear_destination=True)
    folder_id = snapshot.directories[0].folder_id
    target = root / "target"
    other = root / "other"
    b.set_client_paths(snapshot.id, {folder_id: other})
    plan = b.get_installation_plan(snapshot.id, clear_destination=True)
    b.set_client_paths(snapshot.id, {folder_id: target})
    with pytest.raises(ValueError, match="associated folders changed"):
        b.install_with_result(snapshot.id, expected_plan=plan)
    assert not other.exists()
    assert not target.exists()
    (source / "file.txt").write_text("leave origin alone")
    target.mkdir()
    (target / "prior.txt").write_text("back me up")
    plan = b.get_installation_plan(snapshot.id, clear_destination=True)
    result = b.install_with_result(snapshot.id, expected_plan=plan)
    assert result.backup_path.is_file()
    assert (target / "file.txt").read_text() == "captured"
    assert (source / "file.txt").read_text() == "leave origin alone"
    assert a.get_removable_paths(snapshot.id) == []


def test_compare_and_sync_use_mapping_without_rewriting_snapshot_origin(snapshot_workspace):
    root = snapshot_workspace
    source = root / "origin"
    source.mkdir()
    (source / "file.txt").write_text("captured")
    mapped = root / "mapped"
    mapped.mkdir()
    (mapped / "file.txt").write_text("local")
    share = root / "share"
    catalogue = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "client"))
    snapshot = catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[source])
    folder_id = snapshot.directories[0].folder_id
    catalogue.set_client_paths(snapshot.id, {folder_id: mapped})

    report = catalogue.compare_snapshot_with_local(snapshot.id)
    assert report.associations[0].local_path == mapped
    assert report.associations[0].modified
    plan = catalogue.get_sync_plan(snapshot.id)
    assert plan.paths == (mapped,)
    catalogue.sync_with_result(snapshot.id, expected_plan=plan)
    report = catalogue.compare_snapshot_with_local(snapshot.id)
    assert not report.associations[0].modified
    assert (source / "file.txt").read_text() == "captured"
    assert Path(catalogue.get_by_id(snapshot.id).directories[0].original_path) == source


def test_associated_backup_and_restore_follow_each_clients_mapping(snapshot_workspace):
    from pylizlib.core.os.snap import BackupType, SnapshotManager

    root = snapshot_workspace
    source = root / "origin"
    source.mkdir()
    (source / "file.txt").write_text("origin")
    share = root / "share"
    settings_a = SnapshotSettings(client_state_directory=root / "profile-a")
    a = SnapshotCatalogue(share, settings_a)
    b = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-b"))
    snapshot = a.create_snapshot(snap_id="example", name="Example", directory_paths=[source])
    folder_id = snapshot.directories[0].folder_id
    target_a = root / "target-a"
    target_a.mkdir()
    (target_a / "file.txt").write_text("from A")
    target_b = root / "target-b"
    a.set_client_paths(snapshot.id, {folder_id: target_a})
    archive = SnapshotManager(snapshot, share, settings_a).create_backup(root / "backups", "manual", BackupType.ASSOCIATED_DIRECTORIES)
    with pytest.raises(ValueError, match="Configure local paths"):
        b.get_restore_plan(archive)
    b.set_client_paths(snapshot.id, {folder_id: target_b})
    plan = b.get_restore_plan(archive)
    assert plan.targets[0].path == target_b
    b.restore_backup_from_plan(plan)
    assert (target_b / "file.txt").read_text() == "from A"
    assert (source / "file.txt").read_text() == "origin"


def test_second_process_waits_for_catalogue_and_keeps_its_own_mapping(snapshot_workspace):
    import subprocess
    import sys
    from time import monotonic, sleep

    from pylizlib.core.os.snap.storage.coordination import catalogue_access

    root = snapshot_workspace
    source = root / "source"
    source.mkdir()
    share = root / "share"
    a = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-a"))
    snapshot = a.create_snapshot(snap_id="example", name="Example", directory_paths=[source])
    folder_id = snapshot.directories[0].folder_id
    target_a = root / "target-a"
    target_b = root / "target-b"
    waiting = root / "waiting"
    code = """
import sys
from pathlib import Path
from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotSettings, run_snapshot_operation
from pylizlib.core.os.snap.operation import SnapshotOperationPhase
root = Path(sys.argv[1])
catalogue = SnapshotCatalogue(root / "share", SnapshotSettings(client_state_directory=root / "profile-b"))

def observe(update):
    if update.phase == SnapshotOperationPhase.WAITING_FOR_CATALOGUE:
        (root / "waiting").touch()

run_snapshot_operation(lambda: catalogue.set_client_paths("example", {sys.argv[2]: root / "target-b"}), on_update=observe)
"""
    worker = None
    try:
        with catalogue_access(share):
            worker = subprocess.Popen([sys.executable, "-c", code, str(root), folder_id], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            a.set_client_paths(snapshot.id, {folder_id: target_a})
            deadline = monotonic() + 8
            while not waiting.exists() and worker.poll() is None and monotonic() < deadline:
                sleep(0.02)
            assert waiting.exists()
        output, error = worker.communicate(timeout=10)
        assert worker.returncode == 0, output + error
    finally:
        if worker is not None and worker.poll() is None:
            worker.kill()
            worker.communicate(timeout=5)
    b = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-b"))
    assert a.get_client_paths(snapshot.id) == {folder_id: target_a}
    assert b.get_client_paths(snapshot.id) == {folder_id: target_b}


def test_interrupted_client_install_does_not_block_other_profiles(monkeypatch, snapshot_workspace):
    from pylizlib.core.os.snap.operations import install
    from pylizlib.core.os.snap.storage.context import SnapshotStorage
    from pylizlib.core.os.snap.storage.transactions import recover_storage_transactions

    root = snapshot_workspace
    source = root / "source"
    source.mkdir()
    (source / "file.txt").write_text("captured")
    share = root / "share"
    a = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-a"))
    b = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "profile-b"))
    snapshot = a.create_snapshot(snap_id="example", name="Example", directory_paths=[source])
    target = root / "installed"
    a.set_client_paths(snapshot.id, {snapshot.directories[0].folder_id: target})

    def interrupt(*_):
        raise OSError("Interruption before shared metadata update")

    with monkeypatch.context() as patches:
        patches.setattr(install, "complete_local_install", interrupt)
        with pytest.raises(install.SnapshotInstallMetadataError):
            a.install_with_result(snapshot.id)
    assert (target / "file.txt").read_text() == "captured"
    assert not (share / snapshot.id / ".pyliz_transactions").exists()
    assert [entry.id for entry in b.get_all()] == [snapshot.id]
    assert b.get_by_id(snapshot.id).date_last_used is None
    from pylizlib.core.os.snap.serializer import SnapshotSerializer
    from pylizlib.core.os.snap.storage.coordination import catalogue_access

    with catalogue_access(share):
        SnapshotSerializer.update_field(share / snapshot.id / "snapshot.json", "name", "Renamed during interruption")
    recovered = recover_storage_transactions(SnapshotStorage.for_snapshot(a.get_by_id(snapshot.id), share, a.settings))
    assert recovered == ["install"]
    assert b.get_by_id(snapshot.id).date_last_used is not None
    assert b.get_by_id(snapshot.id).name == "Renamed during interruption"
    assert a.get_removable_paths(snapshot.id) == [target]


def test_foreign_legacy_install_reports_only_affected_snapshot(snapshot_workspace):
    from pylizlib.core.os.snap.storage.journal.record import SnapshotTransactionJournal, TransactionRecoveryError

    root = snapshot_workspace
    source = root / "source"
    source.mkdir()
    share = root / "share"
    catalogue = SnapshotCatalogue(share, SnapshotSettings(client_state_directory=root / "client"))
    catalogue.create_snapshot(snap_id="blocked", name="Blocked", directory_paths=[source])
    catalogue.create_snapshot(snap_id="healthy", name="Healthy", directory_paths=[source])
    journal = SnapshotTransactionJournal.begin(share / "blocked", "install", client_id="different-client")
    view = catalogue.get_overview()
    assert [entry.id for entry in view.snapshots] == ["healthy"]
    assert view.unreadable_snapshots[0][0].name == "blocked"
    assert journal.path.is_file()
    with pytest.raises(TransactionRecoveryError):
        catalogue.get_by_id("blocked")
