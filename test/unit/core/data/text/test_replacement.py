"""Bounded reusable literal and regular expression replacements."""

import pytest

from pylizlib.core.data.structured_text import StructuredTextError
from pylizlib.core.data.text.replacement import (
    RegexReplacer,
    TextReplacementLimitError,
    replace_literal_once,
    require_text_size,
)


def test_size_limit_includes_the_exact_boundary():
    require_text_size(4, 4)
    with pytest.raises(TextReplacementLimitError) as error:
        require_text_size(5, 4)
    assert error.value.limit == 4


def test_literal_replacement_requires_one_match_and_preserves_crlf():
    assert replace_literal_once("a=old\r\nb=keep\r\n", "a=old\n", "a=new\n") == "a=new\r\nb=keep\r\n"
    with pytest.raises(StructuredTextError, match="exactly once"):
        replace_literal_once("old old", "old", "new")
    with pytest.raises(StructuredTextError, match="exactly once"):
        replace_literal_once("unchanged", "missing", "new")
    with pytest.raises(StructuredTextError, match="exactly once"):
        replace_literal_once("anything", "", "new")


@pytest.mark.parametrize(
    ("first_only", "expected"),
    [(True, "new-a\r\nold-b\r\n"), (False, "new-a\r\nnew-b\r\n")],
)
def test_regex_backreferences_and_crlf(first_only, expected):
    actual = RegexReplacer.replace(
        "old-a\r\nold-b\r\n",
        r"(?m)^old-(?P<name>\w+)$",
        r"new-\g<name>",
        first_only=first_only,
        max_size=128,
        timeout=1,
    )
    assert actual == expected


def test_regex_validation_rejects_invalid_patterns_and_backreferences():
    with pytest.raises(StructuredTextError, match="Invalid regular expression"):
        RegexReplacer.validate("[", "x")
    with pytest.raises(StructuredTextError, match="Invalid regular expression"):
        RegexReplacer.validate("(x)", r"\2")
    with pytest.raises(StructuredTextError, match="Enter a regular expression"):
        RegexReplacer.validate("", "x")


def test_regex_can_match_carriage_returns_explicitly():
    assert (
        RegexReplacer.replace(
            "first\r\nsecond\r\n",
            r"\r\n",
            " | ",
            first_only=False,
            max_size=128,
            timeout=1,
        )
        == "first | second | "
    )


def test_regex_rejects_missing_matches_and_oversized_input_or_output():
    with pytest.raises(StructuredTextError, match="found no matches"):
        RegexReplacer.replace("unchanged", "missing", "x", first_only=True, max_size=64, timeout=1)
    with pytest.raises(TextReplacementLimitError):
        RegexReplacer.replace("long", "long", "x", first_only=True, max_size=3, timeout=1)
    with pytest.raises(TextReplacementLimitError):
        RegexReplacer.replace("x", "x", "long", first_only=True, max_size=3, timeout=1)


def test_regex_timeout_is_reported_as_a_structured_text_error():
    with pytest.raises(StructuredTextError, match="timed out"):
        RegexReplacer.replace(
            "a" * 10_000 + "!",
            r"(a|aa)+$",
            "x",
            first_only=True,
            max_size=20_000,
            timeout=0.0001,
        )
