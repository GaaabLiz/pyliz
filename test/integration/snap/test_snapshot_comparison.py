"""Public snapshot comparison against real captured and local files."""

import os
from pathlib import Path

import pytest

from pylizlib.core.os.snap import SnapshotCatalogue, SnapshotDiffStatus, SnapshotSettings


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
    assert modified["large.txt"].diff_status is SnapshotDiffStatus.TEXT
    assert modified["large.txt"].text_diff is not None
    assert "-" + "a" * 32 in modified["large.txt"].text_diff
    assert "+" + "b" * 32 in modified["large.txt"].text_diff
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
    assert first.error
    assert not (first.added or first.modified or first.removed)
    assert second.error is None
    assert [entry.relative_path for entry in second.removed] == ["example.txt"]
    with pytest.raises(ValueError, match="No snapshot found"):
        catalogue.compare_snapshot_with_local("unknown")


def test_comparison_returns_complete_changes(snapshot_workspace: Path) -> None:
    """Return every textual change without a report-wide preview budget."""
    local = snapshot_workspace / "local"
    local.mkdir()
    (local / "small.txt").write_bytes(b"old")
    (local / "encoded.txt").write_bytes(b"line")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[local])
    (local / "small.txt").write_bytes(b"new")
    (local / "encoded.txt").write_bytes(b"\xef\xbb\xbfline")
    (folder,) = catalogue.compare_snapshot_with_local("example").associations
    modified = {entry.relative_path: entry for entry in folder.modified}
    assert modified["encoded.txt"].diff_status is SnapshotDiffStatus.ENCODING_ONLY
    assert modified["encoded.txt"].text_diff is None
    assert modified["small.txt"].diff_status is SnapshotDiffStatus.TEXT
    assert "-old" in modified["small.txt"].text_diff
    assert "+new" in modified["small.txt"].text_diff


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


def test_file_comparison_aligns_complete_versions_without_changing_files(snapshot_workspace: Path) -> None:
    """Load one file on demand, even if a folder scan omitted textual previews."""
    local = snapshot_workspace / "local"
    local.mkdir()
    target = local / "notes.txt"
    common = [f"unchanged {i}" for i in range(10)]
    old = "\n".join([*common, "old", "anchor", "removed", "end"]) + "\n"
    new = "\n".join(["added", *common, "new", "anchor", "end"]) + "\n"
    target.write_bytes(old.encode())
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[local])
    association = snapshot.directories[0]
    target.write_bytes(new.encode())

    (folder,) = catalogue.compare_snapshot_with_local(snapshot.id, include_text_previews=False).associations
    (modified,) = folder.modified
    assert modified.diff_status is SnapshotDiffStatus.NOT_REQUESTED
    assert modified.text_diff is None
    diff = catalogue.compare_snapshot_file_with_local(snapshot.id, association.folder_id, modified.relative_path)
    assert diff.status is SnapshotDiffStatus.TEXT
    assert [row.snapshot_line for row in diff.rows if row.snapshot_line is not None] == old.splitlines()
    assert [row.local_line for row in diff.rows if row.local_line is not None] == new.splitlines()
    assert [(row.snapshot_line, row.local_line) for row in diff.rows if row.changed] == [(None, "added"), ("old", "new"), ("removed", None)]
    assert target.read_bytes() == new.encode()
    captured = catalogue.path_catalogue / snapshot.folder_name / association.directory_name / target.name
    assert captured.read_bytes() == old.encode()


@pytest.mark.parametrize(
    ("before", "after", "status"),
    [
        (b"\x00\x01", b"\x00\x02", SnapshotDiffStatus.BINARY),
        (b"one\n", b"\xef\xbb\xbfone\r\n", SnapshotDiffStatus.ENCODING_ONLY),
        (b"same text", b"same text", SnapshotDiffStatus.UNCHANGED),
        (
            b"old",
            b"b" * (128 * 1024) + b"\n" + b"line\n" * 2_001,
            SnapshotDiffStatus.TEXT,
        ),
    ],
    ids=("binary", "encoding", "identical", "complete-file"),
)
def test_file_comparison_reports_unavailable_or_identical_text(snapshot_workspace: Path, before: bytes, after: bytes, status: SnapshotDiffStatus) -> None:
    """Keep binary and identical statuses, while aligning every large-file line."""
    local = snapshot_workspace / "local"
    local.mkdir()
    target = local / "example.txt"
    target.write_bytes(before)
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[local])
    target.write_bytes(after)
    result = catalogue.compare_snapshot_file_with_local(snapshot.id, snapshot.directories[0].folder_id, target.name)
    assert result.status is status
    if status is SnapshotDiffStatus.TEXT:
        assert len(result.rows) > 2_000
        assert result.rows[0].snapshot_line == "old"
        assert result.rows[-1].local_line == "line"
    else:
        assert result.rows == ()


def test_file_comparison_rejects_paths_outside_the_association(snapshot_workspace: Path) -> None:
    """Reject absolute and traversing paths, including on mixed-platform catalogues."""
    local = snapshot_workspace / "local"
    local.mkdir()
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[local])
    folder_id = snapshot.directories[0].folder_id
    unsafe_paths = ["../escape.txt", "/absolute.txt", "a//b", "nested\\..\\file.txt", "a\x00b"]
    if os.name == "nt":
        unsafe_paths.extend(("C:/file.txt", "file.txt:stream"))
    for unsafe in unsafe_paths:
        with pytest.raises(ValueError, match="relative file path"):
            catalogue.compare_snapshot_file_with_local(snapshot.id, folder_id, unsafe)
    with pytest.raises(ValueError, match="has no association"):
        catalogue.compare_snapshot_file_with_local(snapshot.id, "missing", "example.txt")


@pytest.mark.skipif(os.name == "nt", reason="Windows reserves colons in file names")
def test_compare_file_accepts_native_posix_paths(snapshot_workspace: Path) -> None:
    """Use the file name reported by the scan, including a colon valid on POSIX."""
    local = snapshot_workspace / "local"
    local.mkdir()
    target = local / "notes:today.txt"
    target.write_text("before", encoding="utf-8")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    snapshot = catalogue.create_snapshot(snap_id="example", name="Example", directory_paths=[local])
    target.write_text("after", encoding="utf-8")

    changed = catalogue.compare_snapshot_with_local(snapshot.id, include_text_previews=False).associations[0]
    detail = catalogue.compare_snapshot_file_with_local(snapshot.id, changed.folder_id, changed.modified[0].relative_path)
    assert detail.status is SnapshotDiffStatus.TEXT
