"""Bounded text transformations with optional CRLF preservation."""

import re
from io import StringIO
from time import monotonic

import regex

from pylizlib.core.data.structured_text import StructuredTextError

_EXPLICIT_CR = re.compile(r"(?<!\\)(?:\\\\)*\\(?:r|x0[dD]|u000[dD]|015)")


class TextReplacementLimitError(ValueError):
    """The input, intermediate result or encoded output exceeds the configured limit."""

    def __init__(self, limit: int):
        """Construct a size error.

        Args:
            limit (int): Configured upper bound.

        Returns:
            None: The exception carries the configured bound.
        """
        self.limit = limit
        super().__init__(f"Text replacements are limited to {limit} bytes or characters.")


def require_text_size(size: int, limit: int) -> None:
    """Reject input or output over the configured size.

    Args:
        size (int): Length to check in bytes or characters.
        limit (int): Maximum accepted length in the same unit.

    Returns:
        None: Length is within the limit.
    """
    if size > limit:
        raise TextReplacementLimitError(limit)


def _uses_crlf(text: str) -> bool:
    """Identify text consistently using CRLF as the newline convention.

    Args:
        text (str): Source text.

    Returns:
        bool: Whether CRLF can be normalized and restored consistently.
    """
    return "\r\n" in text and "\n" not in text.replace("\r\n", "")


def replace_literal_once(text: str, search: str, replacement: str) -> str:
    """Replace exactly one literal match, preserving a consistent CRLF convention.

    Args:
        text (str): Source text.
        search (str): Literal text to find.
        replacement (str): Literal text to insert.

    Returns:
        str: Updated text.
    """
    crlf = _uses_crlf(text)
    source = text.replace("\r\n", "\n") if crlf else text
    search = search.replace("\r\n", "\n")
    replacement = replacement.replace("\r\n", "\n")
    index = source.find(search)
    if not search or index < 0 or source.find(search, index + 1) != -1:
        raise StructuredTextError("The text to replace must appear exactly once.")
    updated = source[:index] + replacement + source[index + len(search) :]
    return updated.replace("\n", "\r\n") if crlf else updated


class RegexReplacer:
    """Validate backreferences and apply bounded regex replacements."""

    @staticmethod
    def validate(pattern: str, replacement: str) -> None:
        """Check the pattern and replacement references without matching user input.

        Args:
            pattern (str): Regular expression.
            replacement (str): Replacement template.

        Returns:
            None: The pattern and template are valid.
        """
        if not pattern:
            raise StructuredTextError("Enter a regular expression.")
        try:
            compiled = re.compile(pattern)
            names = {index: name for name, index in compiled.groupindex.items()}

            # Use empty groups with the same numbering to validate references.
            groups = "".join(f"(?P<{names[index]}>)" if index in names else "()" for index in range(1, compiled.groups + 1))
            re.compile(groups).sub(replacement, "", count=1)
        except (re.error, IndexError, OverflowError, RecursionError) as error:
            raise StructuredTextError("Invalid regular expression: {error}", error=str(error)) from error

    @classmethod
    def replace(cls, text: str, pattern: str, replacement: str, *, first_only: bool, max_size: int, timeout: float) -> str:
        """Replace one or all matches, preserving CRLF unless the pattern matches CR explicitly.

        Args:
            text (str): Source text.
            pattern (str): Regular expression.
            replacement (str): Replacement template.
            first_only (bool): Stop after the first match.
            max_size (int): Maximum intermediate and output length in characters.
            timeout (float): Total matching deadline in seconds.

        Returns:
            str: Updated text.
        """
        cls.validate(pattern, replacement)
        require_text_size(len(text), max_size)
        crlf = _uses_crlf(text) and "\r" not in pattern and not _EXPLICIT_CR.search(pattern)
        source = text.replace("\r\n", "\n") if crlf else text
        updated = cls._replace(source, pattern, replacement, first_only, max_size, timeout)
        updated = updated.replace("\n", "\r\n") if crlf else updated
        require_text_size(len(updated), max_size)
        return updated

    @staticmethod
    def _replace(text: str, pattern: str, replacement: str, first_only: bool, limit: int, timeout: float) -> str:
        """Apply replacements on text using a common newline convention.

        Args:
            text (str): Prepared source text.
            pattern (str): Validated regular expression.
            replacement (str): Validated replacement template.
            first_only (bool): Stop after the first match.
            limit (int): Maximum intermediate and output length in characters.
            timeout (float): Total matching deadline in seconds.

        Returns:
            str: Updated text before newline restoration.
        """
        output = StringIO()
        found = False
        end = 0
        size = len(text)
        deadline = monotonic() + timeout
        require_text_size(len(replacement), limit)
        references = replacement.count("\\")
        try:
            for match in regex.finditer(pattern, text, timeout=timeout):
                if monotonic() > deadline:
                    raise TimeoutError
                if references:
                    capture_length = max((stop - start for start, stop in match.regs), default=0)
                    require_text_size(len(replacement) + references * capture_length, limit)
                found = True
                expanded = match.expand(replacement)
                size += len(expanded) - (match.end() - match.start())
                require_text_size(size, limit)
                output.write(text[end : match.start()])
                output.write(expanded)
                end = match.end()
                if first_only:
                    break
        except TimeoutError as error:
            raise StructuredTextError("The replacement regular expression timed out.") from error
        except (regex.error, IndexError, OverflowError) as error:
            raise StructuredTextError("Invalid regular expression: {error}", error=str(error)) from error
        if not found:
            raise StructuredTextError("The regular expression found no matches.")
        output.write(text[end:])
        return output.getvalue()
