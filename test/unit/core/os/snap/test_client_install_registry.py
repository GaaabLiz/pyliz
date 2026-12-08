from pathlib import Path

import pytest

from pylizlib.core.os.snap.domain import SnapshotSettings
from pylizlib.core.os.snap.storage.coordination import catalogue_access
from pylizlib.core.os.snap.storage.install_registry import InstalledCopy, InstalledCopyRegistry


def test_catalogue_registry_isolated_per_client(tmp_path):
    catalogue = tmp_path / "share"
    catalogue.mkdir()
    target = tmp_path / "same-absolute-destination"
    record = InstalledCopy("folder", target)
    legacy = InstalledCopyRegistry(catalogue)
    legacy.set("snapshot", [record])

    with catalogue_access(catalogue):
        a = InstalledCopyRegistry.for_catalogue(catalogue, SnapshotSettings(client_state_directory=tmp_path / "a"))
        b = InstalledCopyRegistry.for_catalogue(catalogue, SnapshotSettings(client_state_directory=tmp_path / "b"))
        assert a.path.parent.name == b.path.parent.name
        assert a.get("snapshot") is None
        assert b.get("snapshot") is None
        a.register("snapshot", [record])
        b.set("snapshot", [InstalledCopy("folder", target, "removing")])
        assert a.get("snapshot") == [record]
        assert b.get("snapshot") == [InstalledCopy("folder", target, "removing")]
        assert legacy.get("snapshot") == [record]


@pytest.mark.parametrize("absolute", [True, False])
def test_registry_refuses_nonlocal_configuration(tmp_path, absolute):
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    state = catalogue / "client" if absolute else Path("relative")
    with catalogue_access(catalogue), pytest.raises(ValueError):
        InstalledCopyRegistry.for_catalogue(catalogue, SnapshotSettings(client_state_directory=state))


def test_interrupted_install_requires_original_profile(tmp_path):
    from types import SimpleNamespace

    from pylizlib.core.os.snap.storage.client_state import client_identity
    from pylizlib.core.os.snap.storage.journal.record import SnapshotTransactionJournal, TransactionRecoveryError
    from pylizlib.core.os.snap.storage.journal.recovery import SnapshotRecoveryService

    catalogue = tmp_path / "share"
    snapshot = catalogue / "snapshot"
    snapshot.mkdir(parents=True)
    first = SnapshotSettings(client_state_directory=tmp_path / "first")
    second = SnapshotSettings(client_state_directory=tmp_path / "second")
    with catalogue_access(catalogue):
        owner = client_identity(catalogue, first)
        assert owner == client_identity(catalogue, first)
        assert owner != client_identity(catalogue, second)
        journal = SnapshotTransactionJournal.begin(snapshot, "install", client_id=owner)
        other = SimpleNamespace(path_catalogue=catalogue, settings=second)
        with pytest.raises(TransactionRecoveryError, match="another client profile"):
            SnapshotRecoveryService.recover_one(journal, other)
        assert journal.path.is_file()
