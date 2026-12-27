"""Verify general tree primitives independently of snapshot models."""

import subprocess
import sys
from unittest.mock import Mock

import pytest

from pylizlib.core.os.filesystem.fingerprints import fingerprint_tree
from pylizlib.core.os.filesystem.tree import assert_no_symlinks, exclude_source_directories, iter_files_strict, iter_tree_entries_strict, iter_tree_entry_stats_strict
from pylizlib.core.os.paths.containment import assert_destination_outside_source
from pylizlib.core.os.paths.identity import same_filesystem_entry
from pylizlib.core.os.snap.copy_strategy import SequentialFileCopyStrategy


def test_tree_preserves_empty_directories_and_omits_root(tmp_path):
    """File and entry enumeration share the same strict traversal policy."""
    (tmp_path / "empty").mkdir()
    (tmp_path / "file").write_bytes(b"content")
    assert set(iter_tree_entries_strict(tmp_path)) == {tmp_path / "empty", tmp_path / "file"}
    assert list(iter_files_strict(tmp_path)) == [tmp_path / "file"]
    metadata = dict(iter_tree_entry_stats_strict(tmp_path))
    assert metadata.keys() == {tmp_path / "empty", tmp_path / "file"}
    assert metadata[tmp_path / "file"].st_size == len(b"content")
    assert assert_no_symlinks(tmp_path) is None


def test_exact_source_exclusions_skip_registered_entries_and_keep_similar_names(tmp_path):
    """Only exact registered recovery entries disappear from scans and copies."""
    source = tmp_path / "source"
    source.mkdir()
    registered_file = source / "settings.txt_bck_ABC123"
    registered_file.write_text("retained original", encoding="utf-8")
    registered_directory = source / "assets_bck_DEF456"
    registered_directory.mkdir()
    (registered_directory / "old.bin").write_bytes(b"old")
    user_file = source / "manual_bck_notes.txt"
    user_file.write_text("user data", encoding="utf-8")
    copied = tmp_path / "copy"
    copied_manifest = {}

    with exclude_source_directories((source,), (), exact_paths=(registered_file, registered_directory)):
        assert set(iter_tree_entries_strict(source)) == {user_file}
        assert set(fingerprint_tree(source)) == {".", "manual_bck_notes.txt"}
        assert assert_no_symlinks(source) is None
        SequentialFileCopyStrategy().copy_directory(source, copied, manifest=copied_manifest)

    assert set(item.name for item in copied.iterdir()) == {"manual_bck_notes.txt"}
    assert set(copied_manifest) == {".", "manual_bck_notes.txt"}


def test_recursive_copy_and_filesystem_aliases(tmp_path):
    """Containment follows aliases; identity does not require lexical equality."""
    with pytest.raises(ValueError, match="inside source"):
        assert_destination_outside_source(tmp_path, tmp_path / "child")
    file = tmp_path / "file"
    file.touch()
    alias = tmp_path / "alias"
    alias.hardlink_to(file)
    assert same_filesystem_entry(file, alias)


def test_containment_accepts_native_path_strings(tmp_path):
    """String callers retain the same alias-aware containment policy as Path callers."""
    with pytest.raises(ValueError, match="inside source"):
        assert_destination_outside_source(str(tmp_path), str(tmp_path / "child"))
    assert assert_destination_outside_source(str(tmp_path / "source"), str(tmp_path / "sibling")) is None


def test_general_primitives_import_without_snapshot_dependencies():
    """Reusable filesystem imports must not load the snapshot package."""
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; import pylizlib.core.os.filesystem.tree; import pylizlib.core.os.paths.identity; assert not any(name.startswith('pylizlib.core.os.snap') for name in sys.modules)",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("enumerate_entries", [iter_files_strict, iter_tree_entries_strict, iter_tree_entry_stats_strict])
def test_tree_enumerators_are_lazy_and_propagate_scan_failures(tmp_path, monkeypatch, enumerate_entries):
    """Sharing traversal does not swallow I/O errors or move work to construction."""
    scan = Mock(side_effect=OSError("scan denied"))
    monkeypatch.setattr("pylizlib.core.os.filesystem.tree.os.scandir", scan)
    entries = enumerate_entries(tmp_path)
    scan.assert_not_called()
    with pytest.raises(OSError, match="scan denied"):
        next(entries)
    scan.assert_called_once_with(tmp_path)


def test_nested_source_exclusions_keep_outer_scope(tmp_path):
    outer = tmp_path / "outer"
    inner = tmp_path / "inner"
    outer.touch()
    inner.touch()

    with exclude_source_directories((tmp_path,), (), exact_paths=(outer,)):
        with exclude_source_directories((tmp_path,), (), exact_paths=(inner,)):
            assert list(iter_tree_entries_strict(tmp_path)) == []
        assert list(iter_tree_entries_strict(tmp_path)) == [inner]
    assert set(iter_tree_entries_strict(tmp_path)) == {outer, inner}
