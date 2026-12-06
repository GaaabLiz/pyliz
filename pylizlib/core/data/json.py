"""JSON utility helpers."""

import json
import re
from json import JSONDecodeError
from typing import Any

from pylizlib.core.data.structured_text import StructuredTextError


class JsonUtils:
    """Collection of static helpers to validate and inspect JSON strings."""

    @staticmethod
    def is_valid_json(json_str: str) -> bool:
        """Return ``True`` when the input string contains valid JSON."""

        try:
            json.loads(json_str)
            return True
        except (TypeError, JSONDecodeError):
            return False

    @staticmethod
    def has_keys(json_str: str, keys: list[str]) -> bool:
        """Check whether a JSON object string contains all expected keys.

        :param json_str: JSON string to parse.
        :param keys: Keys that must exist at top-level.
        :return: ``True`` only when parsed JSON is an object containing all keys.
        """

        try:
            json_obj: Any = json.loads(json_str)
            if not isinstance(json_obj, dict):
                return False
            for key in keys:
                if key not in json_obj:
                    return False
            return True
        except (TypeError, JSONDecodeError):
            return False

    @staticmethod
    def clean_json_apici(json_string: str) -> str:
        """Remove optional Markdown code fences around JSON content.

        :param json_string: Raw string that may contain fenced JSON.
        :return: Trimmed JSON string without leading `````json`` or trailing `````.
        """

        if json_string.startswith("```json"):
            json_string = json_string[len("```json") :]
        elif json_string.startswith("```"):
            json_string = json_string[len("```") :]
        if json_string.endswith("```"):
            json_string = json_string[: -len("```")]
        json_string = json_string.strip()
        return json_string


_WHITESPACE = re.compile(r"[ \t\r\n]*")


def _skip_whitespace(text: str, position: int = 0) -> int:
    match = _WHITESPACE.match(text, position)
    assert match is not None
    return match.end()


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise StructuredTextError("JSON contains a duplicate key.")
        result[key] = value
    return result


def _invalid_constant(_constant: str):
    raise StructuredTextError("JSON values must be finite.")


_DECODER = json.JSONDecoder(object_pairs_hook=_unique_object, parse_constant=_invalid_constant)


class JsonFileReplacer:
    """Replace one root value while preserving all other source formatting."""

    @staticmethod
    def validate(key: str, value: str) -> str:
        if not key or "\x00" in key:
            raise StructuredTextError("Enter a JSON key.")
        try:
            value = value.strip(" \t\r\n")
            _DECODER.decode(value)
            return value
        except (ValueError, RecursionError) as error:
            raise StructuredTextError("Enter a valid JSON value.") from error

    @classmethod
    def replace(cls, text: str, key: str, value: str) -> str:
        """Return the document with one existing root member replaced."""
        replacement = cls.validate(key, value)
        try:
            document = _DECODER.decode(text)
        except (ValueError, RecursionError) as error:
            raise StructuredTextError("Could not read the JSON file: {error}", error=str(error)) from error
        if not isinstance(document, dict):
            raise StructuredTextError("The JSON file must contain an object at the root.")
        if key not in document:
            raise StructuredTextError("The JSON key does not exist: {name}", name=key)

        # A full parse above has already checked delimiters and key uniqueness.
        position = _skip_whitespace(text) + 1
        for member in document:
            start = _skip_whitespace(text, position)
            _, end = _DECODER.raw_decode(text, start)
            colon = _skip_whitespace(text, end)
            start = _skip_whitespace(text, colon + 1)
            _, end = _DECODER.raw_decode(text, start)
            if member == key:
                return text[:start] + replacement + text[end:]
            position = _skip_whitespace(text, end) + 1
        raise AssertionError("Parsed JSON key was not found")
