"""Exercise publication and recovery when another writer occupies a target."""

import json
import shutil
from pathlib import Path

import pytest

from pylizlib.core.os.snap import BackupType, Snapshot, SnapshotCatalogue, SnapshotManager, SnapshotSerializer, SnapshotSettings
from pylizlib.core.os.snap.operations import lifecycle
from pylizlib.core.os.snap.storage.journal import swaps
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.transactions import TransactionRecoveryError


@pytest.mark.parametrize(("operation", "diagnostic"), [("create", "creation"), ("duplicate", "publication")])
def test_snapshot_tree_publication_preserves_a_new_external_destination(snapshot_workspace: Path, monkeypatch: pytest.MonkeyPatch, operation: str, diagnostic: str) -> None:
    """Abort a new publication if another writer occupies the target during staging."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    destination = catalogue.path_catalogue / "new-snapshot"
    external_file = destination / "external.txt"
    original_id = "original"
    if operation == "duplicate":
        catalogue.create_snapshot(snap_id=original_id, name="Original", directory_paths=[])
        monkeypatch.setattr(lifecycle, "gen_random_string", lambda _: destination.name)

    write_metadata = SnapshotSerializer.to_json

    def occupy_destination_after_staging(snapshot: Snapshot, path: Path) -> None:
        """Create a competing directory right after the metadata has been staged."""
        write_metadata(snapshot, path)
        if snapshot.id == destination.name:
            destination.mkdir()
            external_file.write_bytes(b"created outside the catalogue")

    monkeypatch.setattr(SnapshotSerializer, "to_json", occupy_destination_after_staging)
    with pytest.raises(FileExistsError, match=f"changed during {diagnostic}"):
        if operation == "create":
            catalogue.create_snapshot(snap_id=destination.name, name="New", directory_paths=[])
        else:
            catalogue.duplicate_by_id(original_id)

    assert list(destination.iterdir()) == [external_file]
    assert external_file.read_bytes() == b"created outside the catalogue"
    assert not (catalogue.path_catalogue / ".pyliz_transactions").exists()


@pytest.fixture(params=["install", "install_merge", "restore_ad", "restore_sd"])
def replacement(request, snapshot_workspace):
    operation = request.param
    source = snapshot_workspace / "source"
    (source / "config").mkdir(parents=True)
    (source / "config" / "saved.txt").write_text("snapshot copy")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    manager = SnapshotManager(snapshot, catalogue.path_catalogue, catalogue.settings)

    if operation.startswith("restore"):
        backup_type = BackupType.SNAPSHOT_DIRECTORY if operation == "restore_sd" else BackupType.ASSOCIATED_DIRECTORIES
        archive = manager.create_backup(snapshot_workspace / "archives", "saved", backup_type)

        def replace():
            catalogue.restore_backup(archive)

        destination = manager.path_snapshot if operation == "restore_sd" else source
    else:

        def replace():
            catalogue.install(snapshot, clear_destination=operation == "install")

        destination = source / "config" if operation == "install_merge" else source
    return replace, destination, catalogue, snapshot.id


@pytest.mark.parametrize("interruption", ["publication_failure", "process_stopped", "replaced_after_publication"])
def test_replacement_preserves_recreated_destination_and_original(replacement, monkeypatch, interruption):
    replace, destination, catalogue, snap_id = replacement
    (destination / "old-only.txt").write_text("previous live content")
    rename = swaps.rename_and_sync
    displaced = []
    actual_publication = destination.with_name("copy-moved-by-other-application")

    def recreate_after_rename(source, target, **kwargs):
        rename(source, target, **kwargs)
        if source == destination and not displaced:
            displaced.append(target)
            if interruption == "replaced_after_publication":
                return
        elif target == destination and interruption == "replaced_after_publication":
            destination.rename(actual_publication)
        else:
            return
        destination.mkdir()
        (destination / "new-only.txt").write_text("other application's content")
        if interruption == "process_stopped":
            raise SystemExit("process stopped after displacing original")
        if interruption == "replaced_after_publication":
            raise OSError("publication failed after moving the stage")

    with monkeypatch.context() as m:
        m.setattr(swaps, "rename_and_sync", recreate_after_rename)
        with pytest.raises(SystemExit if interruption == "process_stopped" else OSError):
            replace()

    (journal_path,) = catalogue.path_catalogue.rglob("journal.json")
    transaction = json.loads(journal_path.read_text())
    assert transaction["version"] == 5
    assert (destination / "new-only.txt").read_text() == "other application's content"
    (original,) = displaced
    assert (original / "old-only.txt").read_text() == "previous live content"
    if interruption == "replaced_after_publication":
        (saved_file,) = actual_publication.rglob("saved.txt")
        assert saved_file.read_text() == "snapshot copy"

    if interruption == "process_stopped" and transaction["operation"] == "snapshot_tree":
        # Whole-tree publication has already decided to commit at this point.
        # It must refuse to publish over the new entry and keep the original.
        with pytest.raises(TransactionRecoveryError):
            catalogue.get_by_id(snap_id)
        assert journal_path.is_file()
        assert (destination / "new-only.txt").is_file()
        assert (original / "old-only.txt").is_file()
        return

    with pytest.raises(TransactionRecoveryError, match="different entry occupies"):
        catalogue.get_by_id(snap_id)
    assert journal_path.is_file()
    assert (original / "old-only.txt").is_file()
    assert (destination / "new-only.txt").is_file()

    # Once the conflicting path is vacant, the original can be restored automatically.
    saved_external_copy = destination.with_name("saved-external-copy")
    destination.rename(saved_external_copy)
    assert catalogue.get_by_id(snap_id) is not None
    assert (destination / "old-only.txt").read_text() == "previous live content"
    assert (saved_external_copy / "new-only.txt").read_text() == "other application's content"
    assert not journal_path.exists()
    retained = RetainedOriginalRegistry.for_catalogue(catalogue.path_catalogue, catalogue.settings).active_paths()
    if transaction["operation"] == "snapshot_tree" or interruption == "replaced_after_publication":
        assert not original.exists()
        assert not retained
    else:
        assert original in retained
        (saved_file,) = original.rglob("saved.txt")
        assert saved_file.read_text() == "snapshot copy"


@pytest.mark.parametrize("operation", ["install", "restore_ad", "restore_sd"])
def test_staging_failure_leaves_a_new_external_target(snapshot_workspace: Path, monkeypatch, operation):
    source = snapshot_workspace / "source"
    source.mkdir()
    (source / "saved.txt").write_text("snapshot copy")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[source])
    manager = SnapshotManager(snapshot, catalogue.path_catalogue, catalogue.settings)
    destination = manager.path_snapshot if operation == "restore_sd" else source
    if operation.startswith("restore"):
        backup_type = BackupType.SNAPSHOT_DIRECTORY if operation == "restore_sd" else BackupType.ASSOCIATED_DIRECTORIES
        archive = manager.create_backup(snapshot_workspace / "archives", "saved", backup_type)
    shutil.rmtree(destination)

    strategy_class = type(catalogue.settings.copy_strategy)

    def fail_before_making_stage(*args, **kwargs):
        destination.mkdir()
        (destination / "new.txt").write_text("must survive")
        raise OSError("staging failed")

    monkeypatch.setattr(strategy_class, "copy_directory", fail_before_making_stage)
    with pytest.raises((RuntimeError, OSError), match="staging failed"):
        if operation == "install":
            catalogue.install(snapshot)
        else:
            catalogue.restore_backup(archive)

    assert (destination / "new.txt").read_text() == "must survive"
    assert not list(catalogue.path_catalogue.rglob("journal.json"))
