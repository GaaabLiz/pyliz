"""Adapt snapshot queries and results to filename and content matching."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

import regex as regex_engine

from pylizlib.core.data.text.matching import _CasefoldTextIndex
from pylizlib.core.data.text.models import TimedPattern
from pylizlib.core.data.text.results import ResultPage
from pylizlib.core.data.text.search import TextFileSearcher, TextMatch
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.callbacks import SnapshotProgressCallback

if TYPE_CHECKING:
    from pylizlib.core.os.snap.searcher import SnapshotSearchParams, SnapshotSearchResult


DETECTION_SAMPLE_BYTES = 8 * 1024


class SnapshotTextOptions:
    """Expose live parameters without copying mutable callback-visible settings.

    Attributes:
        params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
            configuration.
    """

    def __init__(self, params: SnapshotSearchParams):
        """Retain the caller's search parameters by reference.

        Args:
            params (SnapshotSearchParams): Validated snapshot query and limits.

        Returns:
            None: Property reads continue to observe subsequent caller mutations.
        """
        self.params = params

    @property
    def query(self) -> str:
        """Return str: current query text or regular-expression source.

        Returns:
            str: Current query text or regular-expression source.
        """
        return self.params.query

    @property
    def literal(self) -> bool:
        """Return bool: whether the current query mode is literal text.

        Returns:
            bool: Whether the current query mode is literal text.
        """
        from pylizlib.core.os.snap.searcher import QueryType

        return self.params.query_type == QueryType.TEXT

    @property
    def ignore_case(self) -> bool:
        """Return bool: whether literal matching should ignore letter case.

        Returns:
            bool: Whether literal matching should apply Unicode case folding.
        """
        return self.params.ignore_case

    @property
    def encoding(self) -> str | None:
        """Return str | None: explicit codec or automatic-detection selection.

        Returns:
            str | None: Explicit codec or automatic-detection selection.
        """
        return self.params.encoding

    @property
    def chunk_size(self) -> int:
        """Return int: decoded characters requested from each stream read.

        Returns:
            int: Decoded characters requested from each stream read.
        """
        return self.params.chunk_size

    @property
    def max_context_chars(self) -> int:
        """Return int: current maximum regex context in decoded characters.

        Returns:
            int: Current maximum regex context in decoded characters.
        """
        return self.params.max_context_chars

    @property
    def max_line_preview_chars(self) -> int:
        """Return int: current preview width before any truncation ellipses.

        Returns:
            int: Current preview width before any truncation ellipses.
        """
        return self.params.max_line_preview_chars

    @property
    def regex_timeout_seconds(self) -> float:
        """Return float: timeout for each regex matching operation in seconds.

        Returns:
            float: Timeout for each regex matching operation in seconds.
        """
        return self.params.regex_timeout_seconds


class SnapshotMatchPage:
    """Convert generic text matches while preserving snapshot pagination state.

    Attributes:
        page (ResultPage[SnapshotSearchResult]): Bounded result sink retaining remaining offset, limit and
            successful matches.
        snapshot_name (str): Snapshot display label copied into each public search result.
    """

    def __init__(self, page: ResultPage[SnapshotSearchResult], snapshot_name: str):
        """Bind a caller-owned page and the snapshot label for this file.

        Args:
            page (ResultPage[SnapshotSearchResult]): Page mutated by accepted matches.
            snapshot_name (str): Snapshot label copied into each public result.

        Returns:
            None: No matches are added until add or commit is called.
        """
        self.page = page
        self.snapshot_name = snapshot_name

    @property
    def full(self) -> bool:
        """Return bool: whether the underlying page has reached its result limit.

        Returns:
            bool: Whether this bounded page has reached its configured result limit.
        """
        return self.page.full

    def add(self, result: TextMatch) -> None:
        """Convert a generic match and apply the existing offset/limit policy.

        Args:
            result (TextMatch): Matching file, query, starting line and preview.

        Returns:
            None: The underlying page consumes or retains the converted result.
        """
        from pylizlib.core.os.snap.searcher import SnapshotSearchResult

        self.page.add(SnapshotSearchResult(result.file_path, result.query, self.snapshot_name, result.line_number, result.line_content))

    def fork(self) -> SnapshotMatchPage:
        """Return SnapshotMatchPage: an isolated file attempt with remaining limits.

        Returns:
            SnapshotMatchPage: Independent attempt with the remaining offset and capacity; its results can be
                discarded without mutating the parent.
        """
        return SnapshotMatchPage(self.page.fork(), self.snapshot_name)

    def commit(self, child: SnapshotMatchPage) -> None:
        """Merge a completed attempt while retaining caller-owned page identity.

        Args:
            child (SnapshotMatchPage): Successful attempt forked from this page.

        Returns:
            None: Retained results and consumed offset are merged into the parent.
        """
        self.page.commit(child.page)


def compile_snapshot_regex(params: SnapshotSearchParams, *, raise_invalid: bool = False) -> TimedPattern | None:
    """Compile a regex query, with optional propagation of syntax errors.

    Args:
        params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
            configuration.
        raise_invalid (bool): Report invalid syntax as a ValueError for callers that need a strict outcome.

    Returns:
        TimedPattern | None: Compiled regex for REGEX mode, otherwise None; invalid regex syntax is
            logged and also yields None.
    """
    from pylizlib.core.os.snap.searcher import QueryType

    if params.query_type != QueryType.REGEX:
        return None
    try:
        return regex_engine.compile(params.query)
    except regex_engine.error as error:
        if raise_invalid:
            raise ValueError(str(error)) from error
        logger.error(f"Invalid regex pattern provided: {error}")
        return None


def matches_snapshot_filename(
    text: str,
    params: SnapshotSearchParams,
    compiled_regex: TimedPattern | None,
    *,
    strict: bool = False,
) -> bool:
    """Apply the snapshot query to one filename.

    Args:
        text (str): Filename or text string to match using the selected literal/regex policy.
        params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
            configuration.
        compiled_regex (TimedPattern | None): Compiled regex used when literal matching is disabled;
            None produces no regex matches.
        strict (bool): Propagate regex timeouts.

    Returns:
        bool: Whether literal substring or timed regex matching accepts the filename.
    """
    from pylizlib.core.os.snap.searcher import QueryType

    if params.query_type == QueryType.TEXT:
        if params.ignore_case:
            return _CasefoldTextIndex(text).find(params.query, 0) >= 0
        return params.query in text
    if compiled_regex is None:
        return False
    try:
        return bool(compiled_regex.search(text, timeout=params.regex_timeout_seconds))
    except TimeoutError as error:
        if strict:
            raise TimeoutError(f"Regex search timed out while checking '{text}'.") from error
        logger.warning(
            "Regex search timed out while checking a filename after %.3f seconds",
            params.regex_timeout_seconds,
        )
        return False


def search_snapshot_file(
    text_searcher: TextFileSearcher,
    file_path: Path,
    params: SnapshotSearchParams,
    compiled_regex: TimedPattern | None,
    snapshot_name: str,
    page: ResultPage[SnapshotSearchResult],
    on_progress: SnapshotProgressCallback | None,
    total_files: int,
    processed_files: int,
    *,
    strict: bool = False,
) -> bool:
    """Adapt one snapshot file to the shared chunked text search.

    Args:
        text_searcher (TextFileSearcher): Text search engine configured for this snapshot search.
        file_path (Path): Candidate file to open and scan.
        params (SnapshotSearchParams): Live query, encoding and resource limits.
        compiled_regex (TimedPattern | None): Compiled pattern for regular-expression matching.
        snapshot_name (str): Snapshot display label copied into each public search result.
        page (ResultPage[SnapshotSearchResult]): Bounded page for the file's matches.
        on_progress (SnapshotProgressCallback | None): Optional observer for each decoded chunk.
        total_files (int): Candidate-file count for the current snapshot.
        processed_files (int): One-based index of this candidate file.
        strict (bool): Propagate file read and match errors.

    Returns:
        bool: True when the chunk observer returns literal False.
    """
    on_chunk = None if on_progress is None else (lambda: on_progress(file_path.name, total_files, processed_files) if on_progress else None)
    return text_searcher.search_file(file_path, SnapshotTextOptions(params), compiled_regex, SnapshotMatchPage(page, snapshot_name), on_chunk, strict=strict)
