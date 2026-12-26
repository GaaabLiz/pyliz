"""Tests for strict tree fingerprint progress reporting."""

import pytest

from pylizlib.core.os.filesystem.fingerprints import fingerprint_tree


def test_fingerprint_tree_reports_cumulative_bytes_hashed(tmp_path):
    """Progress callbacks receive zero, chunk-level byte counts and the final total."""
    payload = bytes(range(256)) * 8192
    (tmp_path / "payload.bin").write_bytes(payload)
    progress = []

    fingerprint_tree(tmp_path, progress_callback=progress.append)

    assert progress[0] == 0
    assert progress[-1] == len(payload)
    assert progress == sorted(progress)
    assert len(progress) >= 4


def test_fingerprint_tree_rejects_a_file_changed_after_its_read(tmp_path):
    """A file changed while a later sibling is read must invalidate the full scan."""
    first = tmp_path / "first.bin"
    first.write_bytes(b"a")
    nested = tmp_path / "nested"
    nested.mkdir()
    (nested / "second.bin").write_bytes(b"bc")
    changed = False

    def mutate_previously_read_file(total: int) -> None:
        nonlocal changed
        if total > 1 and not changed:
            first.write_bytes(b"concurrent update")
            changed = True

    with pytest.raises(OSError, match="changed while fingerprinting"):
        fingerprint_tree(tmp_path, progress_callback=mutate_previously_read_file)

    assert changed
    assert first.read_bytes() == b"concurrent update"


def test_fingerprint_tree_rejects_a_file_changed_during_its_read(tmp_path):
    """A same-handle write after a chunk read must not produce a stale digest."""
    path = tmp_path / "payload.bin"
    path.write_bytes(b"original")
    changed = False

    def mutate_current_file(total: int) -> None:
        nonlocal changed
        if total > 0 and not changed:
            path.write_bytes(b"concurrent update")
            changed = True

    with pytest.raises(OSError, match="changed while fingerprinting"):
        fingerprint_tree(tmp_path, progress_callback=mutate_current_file)

    assert changed
    assert path.read_bytes() == b"concurrent update"
