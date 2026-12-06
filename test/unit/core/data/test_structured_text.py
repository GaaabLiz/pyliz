"""Verify lossless edits to existing values in INI and JSON documents."""

import pytest

from pylizlib.core.data.ini import IniFileReplacer
from pylizlib.core.data.json import JsonFileReplacer
from pylizlib.core.data.structured_text import StructuredTextError


def test_ini_replacement_preserves_comments_and_line_endings():
    source = "[display]\r\n; units\r\nScale : 100%\r\nmode=auto\r\n"
    assert IniFileReplacer.replace(source, "display", "scale", "125%") == source.replace("100%", "125%")


def test_ini_replacement_rejects_an_inherited_option():
    with pytest.raises(StructuredTextError, match="inherited"):
        IniFileReplacer.replace("[DEFAULT]\nscale=100%\n[display]\n", "display", "scale", "125%")


def test_json_replacement_preserves_other_members_and_layout():
    source = '{\r\n  "nested": {"value": 1},\r\n  "value" : 1\r\n}'
    assert JsonFileReplacer.replace(source, "value", " [2, 3] ") == source.replace('"value" : 1', '"value" : [2, 3]')


def test_json_replacement_reports_missing_and_duplicate_keys():
    with pytest.raises(StructuredTextError, match="does not exist: missing") as error:
        JsonFileReplacer.replace('{"value": 1}', "missing", "2")
    assert error.value.values == {"name": "missing"}
    with pytest.raises(StructuredTextError, match="duplicate key"):
        JsonFileReplacer.replace('{"value": 1, "value": 2}', "value", "3")
