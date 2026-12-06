"""Update one option in a section with Python's ConfigParser."""

import configparser
import re

from pylizlib.core.data.structured_text import StructuredTextError


def new_ini_parser() -> configparser.ConfigParser:
    """Create an INI parser that treats percent signs as literal text."""
    return configparser.ConfigParser(interpolation=None)


def _parse(text: str) -> configparser.ConfigParser:
    parser = new_ini_parser()
    try:
        parser.read_string(text)
    except configparser.Error as error:
        raise StructuredTextError("Could not read the INI file: {error}", error=str(error)) from error
    return parser


def _contents(parser: configparser.ConfigParser) -> dict[str, dict[str, str]]:
    return {section: dict(parser[section]) for section in parser}


def _line_end(line: str) -> str:
    return line[len(line.rstrip("\r\n")) :]


class IniFileReplacer:
    """Change one explicit option and keep unrelated lines and comments intact."""

    @staticmethod
    def validate(section: str, key: str, value: str) -> None:
        if not section.strip() or not key.strip():
            raise StructuredTextError("Enter an INI section and key.")
        if any(character in section + key + value for character in "\r\n\x00"):
            raise StructuredTextError("INI replacements must be single-line text.")

    @classmethod
    def replace(cls, text: str, section: str, key: str, value: str) -> str:
        """Return the document with one existing option replaced."""
        cls.validate(section, key, value)
        parser = _parse(text)
        if section not in parser or not parser.has_option(section, key):
            raise StructuredTextError("The INI section or key does not exist.")
        parser.set(section, key, value)

        updated = cls._update_source(text, section, key, value, parser)
        if updated is None:
            raise StructuredTextError("The INI key is inherited or cannot be updated in place.")
        return updated

    @staticmethod
    def _update_source(text: str, section: str, key: str, value: str, parser: configparser.ConfigParser) -> str | None:
        lines = text.splitlines(keepends=True)
        current_section = ""
        option = re.compile(rf"([ \t]*{re.escape(key)}[ \t]*[=:][ \t]*)", re.IGNORECASE)
        for index, line in enumerate(lines):
            stripped = line.strip()
            if header := parser.SECTCRE.match(stripped):
                current_section = header["header"]
            if current_section != section or not (match := option.match(line)):
                continue
            indent = len(line) - len(line.lstrip())
            end = index + 1
            keep = []
            while end < len(lines):
                following = lines[end]
                stripped = following.strip()
                if not stripped or stripped.startswith(("#", ";")):
                    keep.append(following)
                elif len(following) - len(following.lstrip()) <= indent:
                    break
                end += 1
            updated = "".join([*lines[:index], match[1] + value + _line_end(line), *keep, *lines[end:]])
            if _contents(_parse(updated)) == _contents(parser):
                return updated
        return None
