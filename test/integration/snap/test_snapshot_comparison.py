"""Public snapshot comparison against real captured and local files."""

import os
from pathlib import Path

import pytest

from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotDiffStatus, SnapshotSettings
from pylizlib.core.os.snap.operations import comparison


def test_comparison_groups_file_changes_and_formats_text_diffs(snapshot_workspace: Path) -> None:
    """Compare contents even when the size and modification time match."""
    local = snapshot_workspace / "screenshots"
    nested = local / "notes"
    nested.mkdir(parents=True)
    (nested / "changed.txt").write_bytes(b"first\nold\nlast")
    (nested / "removed.txt").write_bytes(b"gone")
    (local / "unchanged.txt").write_bytes(b"unchanged")
    (local / ".hidden").write_bytes(b"old hidden")
    (local / "binary.dat").write_bytes(b"\x00\x01\xff")
    (local / "large.txt").write_bytes(b"a" * (128 * 1024 + 1))

    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[local])
    existing = nested / "changed.txt"
    original_stat = existing.stat()
    existing.write_bytes(b"first\nnew\nlast")
    os.utime(existing, ns=(original_stat.st_atime_ns, original_stat.st_mtime_ns))
    (nested / "removed.txt").unlink()
    (nested / "added.txt").write_bytes(b"added")
    (local / ".hidden").write_bytes(b"new hidden")
    (local / "binary.dat").write_bytes(b"\x00\x02\xff")
    (local / "large.txt").write_bytes(b"b" * (128 * 1024 + 1))

    report = catalogue.compare_snapshot_with_local(snapshot.id)
    assert (report.snapshot_id, report.snapshot_name) == (snapshot.id, snapshot.name)
    (folder,) = report.associations
    assert folder.error is None
    assert folder.folder_id == snapshot.directories[0].folder_id
    assert folder.local_path == local.resolve()
    assert [(entry.relative_path, entry.size_bytes) for entry in folder.added] == [("notes/added.txt", 5)]
    assert [(entry.relative_path, entry.size_bytes) for entry in folder.removed] == [("notes/removed.txt", 4)]
    modified = {entry.relative_path: entry for entry in folder.modified}
    assert list(modified) == [".hidden", "binary.dat", "large.txt", "notes/changed.txt"]
    assert modified["binary.dat"].diff_status is SnapshotDiffStatus.BINARY
    assert modified["binary.dat"].text_diff is None
    assert modified["large.txt"].diff_status is SnapshotDiffStatus.TOO_LARGE
    note = modified["notes/changed.txt"]
    assert note.snapshot_size_bytes == note.local_size_bytes == len(b"first\nold\nlast")
    assert note.diff_status is SnapshotDiffStatus.TEXT
    assert note.text_diff is not None
    assert note.text_diff.startswith("--- snapshot\n+++ local\n")
    assert "\n-old\n+new\n" in note.text_diff
    assert "\\ No newline at end of file\n" in note.text_diff
    assert existing.read_bytes() == b"first\nnew\nlast"
    assert catalogue.get_by_id(snapshot.id).date_last_used is None


def test_comparison_does_not_count_an_unavailable_folder_as_removed(snapshot_workspace: Path) -> None:
    """Keep the other associations usable if one original path cannot be scanned."""
    unavailable = snapshot_workspace / "unavailable"
    available = snapshot_workspace / "available"
    for folder in (unavailable, available):
        folder.mkdir()
        (folder / "example.txt").write_bytes(b"version")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[unavailable, available])
    unavailable.rename(snapshot_workspace / "disconnected")
    (available / "example.txt").unlink()

    first, second = catalogue.compare_snapshot_with_local("example").associations
    assert first.local_path == unavailable.resolve()
    assert first.error and str(unavailable) in first.error
    assert not (first.added or first.modified or first.removed)
    assert second.error is None
    assert [entry.relative_path for entry in second.removed] == ["example.txt"]
    with pytest.raises(ValueError, match="No snapshot found"):
        catalogue.compare_snapshot_with_local("unknown")


def test_comparison_preserves_binary_and_budget_limited_changes(snapshot_workspace: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The preview resource cap does not truncate the change lists."""
    local = snapshot_workspace / "local"
    local.mkdir()
    (local / "small.txt").write_bytes(b"old")
    (local / "encoded.txt").write_bytes(b"line")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[local])
    (local / "small.txt").write_bytes(b"new")
    (local / "encoded.txt").write_bytes(b"\xef\xbb\xbfline")
    monkeypatch.setattr(comparison, "_PREVIEW_REPORT_CHARS", 3)
    (folder,) = catalogue.compare_snapshot_with_local("example").associations
    assert [(entry.relative_path, entry.diff_status, entry.text_diff) for entry in folder.modified] == [
        ("encoded.txt", SnapshotDiffStatus.ENCODING_ONLY, None),
        ("small.txt", SnapshotDiffStatus.BUDGET_EXHAUSTED, None),
    ]


def test_comparison_does_not_follow_links(snapshot_workspace: Path) -> None:
    """Record an unsafe live tree as unreadable rather than inspecting a linked file."""
    local = snapshot_workspace / "local"
    local.mkdir()
    external = snapshot_workspace / "external"
    external.write_bytes(b"external")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[local])
    try:
        (local / "link").symlink_to(external)
    except OSError as error:
        pytest.skip(f"Symbolic links are unavailable: {error}")

    (folder,) = catalogue.compare_snapshot_with_local("example").associations
    assert folder.error and "symbolic link" in folder.error
    assert not (folder.added or folder.modified or folder.removed)
