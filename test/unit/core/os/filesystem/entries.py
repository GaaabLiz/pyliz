from pathlib import Path
from types import SimpleNamespace

from pylizlib.core.os.filesystem.entries import is_hidden_entry


def test_hidden_entry_uses_supplied_metadata():
    assert is_hidden_entry(Path(".hidden"))
    assert is_hidden_entry(Path("hidden"), SimpleNamespace(st_file_attributes=2))
    assert not is_hidden_entry(Path("visible"), SimpleNamespace(st_file_attributes=0))
