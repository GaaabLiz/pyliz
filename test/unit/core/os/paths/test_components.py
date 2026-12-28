from pathlib import Path

import pytest

from pylizlib.core.os.paths.lexical import matches_extension, validate_directory_component


@pytest.mark.parametrize("value", ["", ".", "..", "a/b", "a\\b", "C:", "\0"])
def test_component_rejects_unsafe_names(value):
    with pytest.raises(ValueError):
        validate_directory_component(value)


def test_component_preserves_spelling():
    assert validate_directory_component(" name ") == " name "
    assert validate_directory_component("", allow_empty=True) == ""


def test_extension_filter():
    path = Path("file.TAR.GZ")
    assert matches_extension(path, ["tar.gz"])
    assert matches_extension(path, [".GZ"])
    assert matches_extension(path, [])
    assert not matches_extension(path, ["tar", ""])
