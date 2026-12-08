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
    target_a = root / "target-a"
    target_b = root / "target-b"
    a.set_client_paths(snapshot.id, {folder_id: target_a})
    assert b.get_client_paths(snapshot.id) == {}
    b.set_client_paths(snapshot.id, {folder_id: target_b})
    assert a.get_client_paths(snapshot.id) == {folder_id: target_a}
    assert b.get_client_paths(snapshot.id) == {folder_id: target_b}
    assert a.get_by_id(snapshot.id).directories[0].original_path == str(source)
    with pytest.raises(ValueError):
        b.set_client_paths(snapshot.id, {folder_id: share / "unsafe"})

    archive = root / "export.zip"
    a.export_catalogue(root, archive.name)
    with ZipFile(archive) as exported:
        assert all(".pyliz_client_paths" not in name for name in exported.namelist())
