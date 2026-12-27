"""Tests for identity-checked retained-original records."""

from pylizlib.core.os.snap.domain import SnapshotSettings
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry


def test_registry_tracks_exact_retained_paths_and_rejects_reused_names(tmp_path):
    """A new user entry at a previously retained path must stay in source scans."""
    catalogue = tmp_path / "catalogue"
    catalogue.mkdir()
    source = tmp_path / "source"
    source.mkdir()
    original = source / "settings.txt"
    original.write_text("new content", encoding="utf-8")
    retained = source / "settings.txt_bck_ABC123"
    retained.write_text("old content", encoding="utf-8")

    registry = RetainedOriginalRegistry.for_catalogue(catalogue, SnapshotSettings())
    registry.register_transaction(
        "snapshot-1",
        "transaction-1",
        "install",
        [{"destination": str(original), "backup": str(retained), "had_original": True}],
    )

    assert registry.paths_below((source,)) == (retained,)
    assert registry.active_paths() == (retained,)

    moved = source / "previous-copy"
    retained.rename(moved)
    retained.write_text("user-created data", encoding="utf-8")

    assert registry.paths_below((source,)) == ()
    assert moved.read_text(encoding="utf-8") == "old content"
    assert retained.read_text(encoding="utf-8") == "user-created data"
