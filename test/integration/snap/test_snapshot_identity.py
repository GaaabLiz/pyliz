"""Identity distinguishes the same snapshot from a newly published tree."""

import os
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest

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
    archive = SnapshotManager(snapshot, catalogue.path_catalogue, catalogue.settings).create_backup(backups, "test", BackupType.SNAPSHOT_DIRECTORY)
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


@pytest.mark.skipif(os.name != "posix", reason="POSIX directory modes")
def test_identity_provisioning_honours_shared_umask_and_existing_mode(snapshot_workspace: Path) -> None:
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue")
    catalogue.create_snapshot(snap_id="shared", name="Shared", directory_paths=[])
    catalogue.create_snapshot(snap_id="existing", name="Existing", directory_paths=[])
    shared = catalogue.path_catalogue / "shared" / ".pyliz_client_paths"
    existing = catalogue.path_catalogue / "existing" / ".pyliz_client_paths"
    existing.mkdir(mode=0o700)
    original_mode = stat.S_IMODE(existing.stat().st_mode)
    previous = os.umask(0o007)
    try:
        assert catalogue.snapshot_identity("shared", provision=True)
        assert catalogue.snapshot_identity("existing", provision=True)
    finally:
        os.umask(previous)
    assert stat.S_IMODE(shared.stat().st_mode) == 0o770
    assert stat.S_IMODE(existing.stat().st_mode) == original_mode


@pytest.mark.skipif(getattr(os, "geteuid", lambda: -1)() != 0, reason="Changing POSIX UID requires root")
def test_identity_and_mapping_are_accessible_to_distinct_users() -> None:
    # Use an independently traversable fixture, away from
    # pytest's private root. No changes to host accounts are needed.
    with TemporaryDirectory(prefix="pyliz-shared-users-", dir="/private/tmp" if sys.platform == "darwin" else "/tmp") as work:
        root = Path(work)
        group = 23150
        os.chown(root, -1, group)
        root.chmod(0o2770)
        source = Path(__file__).resolve().parents[3]
        program = """
import os
import sys
import os
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
sys.path.insert(0, sys.argv[2])
from pylizlib.core.os.snap.storage.snapshot_identity import ensure_snapshot_identity, read_snapshot_identity
from pylizlib.core.os.snap.storage.paths import CLIENT_PATHS_DIRECTORY

root = Path(sys.argv[1])
os.umask(0o007)
if sys.argv[3] == 'first':
    print(ensure_snapshot_identity(root))
else:
    token = read_snapshot_identity(root)
    assert token
    (root / CLIENT_PATHS_DIRECTORY / 'second-client.json').write_text('{}')
    print(token)
"""
        tokens = [
            subprocess.check_output(
                [sys.executable, "-c", program, str(root), str(source), role],
                user=uid,
                group=group,
                extra_groups=[],
                text=True,
                cwd=root,
                env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            ).strip()
            for uid, role in ((23151, "first"), (23152, "second"))
        ]
        assert tokens[0] == tokens[1]
        assert (root / ".pyliz_client_paths" / "second-client.json").stat().st_uid == 23152
