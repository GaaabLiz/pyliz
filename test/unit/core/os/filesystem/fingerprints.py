"""Tests for strict tree fingerprint progress reporting."""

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
