"""
Full-text and filename search across snapshot contents.

Searches decode common text encodings, read content in bounded chunks, and keep
result pages bounded. Regex content searches are multiline and have a timeout
and a configurable maximum context window.

Classes:
    QueryType            – Enum: TEXT | REGEX.
    SearchTarget         – Enum: FILE_NAME | FILE_CONTENT.
    SnapshotSearchParams – Parameters for a search operation.
    SnapshotSearchResult – A single match found during a search.
    SnapshotSearcher     – Executes searches across snapshot directories.
"""

from __future__ import annotations

import codecs
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Optional, Protocol

import regex as regex_engine

from pylizlib.core.data.text.models import TimedPattern
from pylizlib.core.data.text.results import ResultPage as _ResultPage
from pylizlib.core.data.text.search import TextFileSearcher
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.tree import iter_tree_entry_stats_strict
from pylizlib.core.os.snap.callbacks import SnapshotProgressCallback
from pylizlib.core.os.snap.catalogue import SnapshotCatalogue
from pylizlib.core.os.snap.domain import Snapshot
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.storage.coordination import observer_callback


class QueryType(Enum):
    """Select literal text or timed regular-expression matching.

    Attributes:
        TEXT (QueryType): Case-sensitive literal substring search.
        REGEX (QueryType): regex-engine matching with the configured per-call timeout.
    """

    TEXT = "text"
    REGEX = "regex"


class SearchTarget(Enum):
    """Select which part of each candidate file is searched.

    Attributes:
        FILE_NAME (SearchTarget): Match the basename without decoding file contents.
        FILE_CONTENT (SearchTarget): Decode content and retain at most one result per starting line.
    """

    FILE_NAME = "name"
    FILE_CONTENT = "content"


@dataclass
class SnapshotSearchResult:
    """Represents a single search result within a snapshot file.

    A content match is reported once per matching line. For a multiline match,
    ``line_number`` and ``line_content`` refer to the line where the match starts.

    Attributes:
        file_path (Path): Native file path associated with the match or current scan.
        searched_text (str): Query text or regex source at the time this result was recorded.
        snapshot_name (str): Snapshot display label copied into each public search result.
        line_number (Optional[int]): One-based starting line of a content match; None for filename-only results.
        line_content (Optional[str]): Stripped content-line preview, possibly with ellipses; None for filename-
            only results.
    """

    file_path: Path
    searched_text: str
    snapshot_name: str
    line_number: Optional[int] = None
    line_content: Optional[str] = None


@dataclass(frozen=True)
class SnapshotSearchReport:
    """A bounded result page with its completion status.

    Attributes:
        results (list[SnapshotSearchResult]): Matches in traversal order, limited to the requested page.
        cancelled (bool): The progress observer stopped the search.
        result_limit_exceeded (bool): At least one additional match exists beyond the page.
        file_limit_exceeded (bool): At least one candidate file was excluded by the file limit.
    """

    results: list[SnapshotSearchResult]
    cancelled: bool = False
    result_limit_exceeded: bool = False
    file_limit_exceeded: bool = False


@dataclass
class SnapshotSearchParams:
    """Search query and resource limits for a search operation.

    ``max_results`` and ``result_offset`` provide a bounded result page;
    ``search_list`` applies that page across the full list of snapshots.
    ``max_files`` caps the candidate paths retained for a search. Content is
    read in ``chunk_size`` blocks, with each result's line preview capped by
    ``max_line_preview_chars``. ``max_context_chars`` bounds retained regex context; it is not a strict
    maximum match length. Matches spanning beyond retained context are not
    guaranteed and can depend on chunk and EOF boundaries. ``encoding=None`` recognizes UTF-8 and UTF-16/32 BOMs, an ASCII-heavy
    bomless UTF-16 layout, UTF-8, then Windows-1252 fallback.

    Attributes:
        query (str): Query text or regex source; regex syntax is compiled at search time.
        search_target (SearchTarget): FILE_NAME for basename matching or FILE_CONTENT for decoded text.
        query_type (QueryType): TEXT for literal substring matching or REGEX for timed regex matching.
        extensions (list[str]): Case-insensitive suffix filters, with optional leading dots and compound suffixes;
            empty accepts all files.
        encoding (str | None): Explicit text codec, or None for the current BOM/UTF/Windows-1252 detection policy.
        max_files (int): Maximum candidate paths retained per snapshot, default 10000.
        max_results (int): Maximum retained page results, default 1000; zero produces an empty page.
        result_offset (int): Number of matching starting lines/names skipped across the complete search page.
        chunk_size (int): Decoded characters requested per stream read; default 65536, rather than a byte limit.
        max_context_chars (int): Retained regex-context budget in characters. It is not a hard maximum match
            length; spans beyond retained context are not guaranteed.
        max_line_preview_chars (int): Maximum preview characters before truncation ellipses, default 4096.
        regex_timeout_seconds (float): Timeout per regex call/window, default 0.1 seconds; not a global query
            deadline.
    """

    query: str
    search_target: SearchTarget = SearchTarget.FILE_CONTENT
    query_type: QueryType = QueryType.TEXT
    extensions: list[str] = field(default_factory=list)
    encoding: str | None = None
    max_files: int = 10_000
    max_results: int = 1_000
    result_offset: int = 0
    chunk_size: int = 64 * 1024
    max_context_chars: int = 1024 * 1024
    max_line_preview_chars: int = 4_096
    regex_timeout_seconds: float = 0.1

    def __post_init__(self) -> None:
        """Reject invalid limits before any filesystem work begins.

        Returns:
            None: No return value.

        Raises:
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
            LookupError: If an explicit encoding name is not a recognized codec.

        Notes:
            This validates numeric bounds and looks up an explicit codec. It does not compile query regex syntax or
            make the mutable configuration immutable; regex compilation happens when searching.
        """
        if self.max_files < 1:
            raise ValueError("max_files must be at least 1")
        if self.max_results < 0:
            raise ValueError("max_results cannot be negative")
        if self.result_offset < 0:
            raise ValueError("result_offset cannot be negative")
        if self.chunk_size < 1:
            raise ValueError("chunk_size must be at least 1")
        if self.max_context_chars < 1:
            raise ValueError("max_context_chars must be at least 1")
        if self.max_line_preview_chars < 1:
            raise ValueError("max_line_preview_chars must be at least 1")
        if self.regex_timeout_seconds <= 0:
            raise ValueError("regex_timeout_seconds must be greater than 0")
        if self.encoding is not None:
            codecs.lookup(self.encoding)


class SnapshotPathLookup(Protocol):
    """The only catalogue capability required by snapshot searching."""

    def get_snap_directory_path(self, snap: Snapshot) -> Path | None:
        """Resolve a stored snapshot using the catalogue's current lookup policy.

        Args:
            snap (Snapshot): Snapshot model identifying the stored tree or operation target.

        Returns:
            Path | None: Validated stored directory when present, otherwise None; catalogue recovery may run before
                lookup.

        Notes:
            The catalogue implementation can invoke recovery while resolving the snapshot. Callers must not assume
            that this capability is filesystem-read-only.
        """
        ...


class SnapshotSearcher:
    """Search snapshot files with bounded memory, cancellation, and regex limits.

    Attributes:
        catalogue (SnapshotPathLookup): Catalogue capability used to resolve stored snapshot paths, including its
            recovery policy.
    """

    _DETECTION_SAMPLE_BYTES = 8 * 1024

    def __init__(self, catalogue: SnapshotCatalogue):
        """Initialize the searcher with the catalogue path lookup it needs.

        Args:
            catalogue (SnapshotCatalogue): Catalogue capability used to resolve stored snapshot paths, including its
                recovery policy.

        Returns:
            None: No return value.
        """
        self.catalogue: SnapshotPathLookup = catalogue
        self._text_searcher = TextFileSearcher(self._DETECTION_SAMPLE_BYTES)

    def search(
        self,
        snapshot: Snapshot,
        params: SnapshotSearchParams,
        on_progress: Optional[SnapshotProgressCallback] = None,
    ) -> list[SnapshotSearchResult]:
        """Search one snapshot and return at most ``params.max_results`` matches.

        Args:
            snapshot (Snapshot): Snapshot model used or mutated by this operation; association identities are retained
                where documented.
            params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
                configuration.
            on_progress (Optional[SnapshotProgressCallback]): Optional observer called with (filename, total_files,
                processed_files), also during chunks; only literal False cancels the current snapshot.

        Returns:
            list[SnapshotSearchResult]: At most max_results matches after result_offset, in existing traversal order.
                Content produces at most one result per starting line.

        Notes:
            A content result represents one starting line, including for multiline regexes. Offsets/results count
            those lines, not every occurrence. Only literal False from the observer cancels the current snapshot.
            Observer exceptions propagate unchanged; file read/decode errors are logged and skipped.
        """
        page = self._new_page(params)
        compiled_regex = self._compile_regex(params)
        if params.query_type == QueryType.REGEX and compiled_regex is None:
            return page.results

        with self._catalogue_read():
            snapshot_path = self.catalogue.get_snap_directory_path(snapshot)
            cancelled, _ = self._search_in_snapshot_path(snapshot, snapshot_path, params, compiled_regex, observer_callback(on_progress), page)
            if cancelled:
                report_phase(SnapshotOperationPhase.CANCELLED)
        logger.debug("Finished snapshot search snapshot=%s results=%s", snapshot.id, len(page.results))
        return page.results

    def search_with_report(
        self,
        snapshot: Snapshot,
        params: SnapshotSearchParams,
        on_progress: SnapshotProgressCallback | None = None,
    ) -> SnapshotSearchReport:
        """Search a snapshot and report cancellation and exceeded limits.

        Args:
            snapshot (Snapshot): Snapshot whose stored content is searched. For a SnapshotCatalogue, its ID
                selects the current persisted snapshot.
            params (SnapshotSearchParams): Query and limits for the returned page.
            on_progress (SnapshotProgressCallback | None): Observer whose literal False cancels the search.
                During discovery the name identifies a scanned entry, and both counters are zero.

        Returns:
            SnapshotSearchReport: Results and observed reasons why the search or page is incomplete.

        Raises:
            ValueError: The regular expression is invalid or the stored tree contains a link.
            OSError: A stored snapshot directory or candidate file cannot be read.
            UnicodeError: A candidate text file cannot be decoded.
            TimeoutError: The regex matching time budget was exceeded.
            SnapshotBusyError: A competing operation holds the catalogue.

        Notes:
            A SnapshotCatalogue reloads the stored snapshot under the same lock
            held throughout the scan, so the associations and contents come from
            the same version.
        """
        pattern = self._compile_regex(params, raise_invalid=True)
        with self._catalogue_read():
            if isinstance(self.catalogue, SnapshotCatalogue):
                stored = self.catalogue.get_by_id(snapshot.id)
                if stored is None:
                    raise FileNotFoundError(f"Could not load stored snapshot '{snapshot.id}'.")
                snapshot = stored
            snapshot_path = self.catalogue.get_snap_directory_path(snapshot)

            # Allow one extra match to distinguish a full page from a truncated one.
            page = _ResultPage(params.result_offset, params.max_results + 1)
            cancelled, file_limit_exceeded = self._search_in_snapshot_path(snapshot, snapshot_path, params, pattern, observer_callback(on_progress), page, detailed=True)
        if cancelled:
            report_phase(SnapshotOperationPhase.CANCELLED)
        return SnapshotSearchReport(page.results[: params.max_results], cancelled, page.full, file_limit_exceeded)

    @staticmethod
    def validate_query(params: SnapshotSearchParams) -> None:
        """Validate the query before launching a background search.

        Args:
            params (SnapshotSearchParams): Query text and matching mode.

        Returns:
            None: The query is valid.

        Raises:
            ValueError: The regular expression is invalid.
        """
        SnapshotSearcher._compile_regex(params, raise_invalid=True)

    def search_list(
        self,
        snapshots: list[Snapshot],
        params: SnapshotSearchParams,
        on_progress: Optional[SnapshotProgressCallback] = None,
    ) -> list[SnapshotSearchResult]:
        """Search snapshots in order, applying one bounded page across all of them.

        Args:
            snapshots (list[Snapshot]): Snapshot models processed in supplied order; search pagination spans the whole
                list.
            params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
                configuration.
            on_progress (Optional[SnapshotProgressCallback]): Optional observer called with (filename, total_files,
                processed_files), also during chunks; only literal False cancels the current snapshot.

        Returns:
            list[SnapshotSearchResult]: One bounded page shared across the supplied snapshot order; max_files and
                callback cancellation remain scoped to each snapshot.

        Notes:
            One offset/limit page spans all snapshots. max_files and literal-False cancellation apply to each current
            snapshot, so later snapshots may still be searched. Encoding retry discards the failed file attempt before
            committing results.
        """
        page = self._new_page(params)
        compiled_regex = self._compile_regex(params)
        if params.query_type == QueryType.REGEX and compiled_regex is None:
            return page.results

        callback = observer_callback(on_progress)
        with self._catalogue_read():
            for snapshot in snapshots:
                if page.full:
                    break
                snapshot_path = self.catalogue.get_snap_directory_path(snapshot)
                self._search_in_snapshot_path(snapshot, snapshot_path, params, compiled_regex, callback, page)
        return page.results

    @contextmanager
    def _catalogue_read(self) -> Iterator[None]:
        """Hold the catalogue throughout discovery and content reads.

        Yields:
            None: The catalogue gate is held when the path provider is a SnapshotCatalogue.
        """
        if isinstance(self.catalogue, SnapshotCatalogue):
            with self.catalogue._access(write=False):
                yield
        else:
            yield

    @staticmethod
    def _new_page(params: SnapshotSearchParams) -> _ResultPage:
        """Create a result page using the caller's pagination limits.

        Args:
            params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
                configuration.

        Returns:
            _ResultPage: Empty bounded page initialized with the requested global offset and limit.
        """
        return _ResultPage(params.result_offset, params.max_results)

    @staticmethod
    def _compile_regex(params: SnapshotSearchParams, *, raise_invalid: bool = False) -> Optional[TimedPattern]:
        """Compile a regex query, with optional propagation of syntax errors.

        Args:
            params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
                configuration.
            raise_invalid (bool): Report invalid syntax as a ValueError for callers that need a strict outcome.

        Returns:
            Optional[TimedPattern]: Compiled regex for REGEX mode, otherwise None; invalid regex syntax is
                logged and also yields None.
        """
        if params.query_type != QueryType.REGEX:
            return None
        try:
            return regex_engine.compile(params.query)
        except regex_engine.error as error:
            if raise_invalid:
                raise ValueError(str(error)) from error
            logger.error(f"Invalid regex pattern provided: {error}")
            return None

    def _search_in_snapshot_path(
        self,
        snapshot: Snapshot,
        snapshot_path: Path | None,
        params: SnapshotSearchParams,
        compiled_regex: Optional[TimedPattern],
        on_progress: Optional[SnapshotProgressCallback],
        page: _ResultPage,
        *,
        detailed: bool = False,
    ) -> tuple[bool, bool]:
        """Search a resolved snapshot directory into an existing bounded page.

        Args:
            snapshot (Snapshot): Snapshot model used or mutated by this operation; association identities are retained
                where documented.
            snapshot_path (Path | None): Stored snapshot directory to validate or search.
            params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
                configuration.
            compiled_regex (Optional[TimedPattern]): Compiled regex used when literal matching is disabled;
                None produces no regex matches.
            on_progress (Optional[SnapshotProgressCallback]): Optional observer called with (filename, total_files,
                processed_files), also during chunks; only literal False cancels the current snapshot.
            page (_ResultPage): Bounded result sink retaining remaining offset, limit and successful matches.
            detailed (bool): Check for an extra candidate and propagate scan errors.

        Returns:
            tuple[bool, bool]: Observer cancellation and candidate limit exceeded, respectively.
        """
        if page.full:
            return False, False
        if not snapshot_path or not snapshot_path.is_dir():
            message = f"Snapshot path '{snapshot_path}' for snapshot id '{snapshot.id}' does not exist or is not a directory."
            if detailed:
                raise FileNotFoundError(message)
            logger.warning(message)
            return False, False

        report_phase(SnapshotOperationPhase.SEARCHING, detail=snapshot.name)
        files_to_search, cancelled = self._collect_files(
            snapshot,
            snapshot_path,
            params.extensions,
            params.max_files + int(detailed),
            strict=detailed,
            on_progress=on_progress if detailed else None,
        )
        if cancelled:
            return True, False
        file_limit_exceeded = len(files_to_search) > params.max_files
        if file_limit_exceeded:
            files_to_search.pop()
        total_files = len(files_to_search)
        for index, file_path in enumerate(files_to_search, 1):
            if page.full:
                break
            report_phase(SnapshotOperationPhase.SEARCHING, progress=100 * (index - 1) // total_files, detail=file_path.name)
            if on_progress and on_progress(file_path.name, total_files, index) is False:
                return True, file_limit_exceeded

            if params.search_target == SearchTarget.FILE_NAME:
                if self._matches(file_path.name, params, compiled_regex, strict=detailed):
                    page.add(
                        SnapshotSearchResult(
                            file_path=file_path,
                            searched_text=params.query,
                            snapshot_name=snapshot.name,
                        )
                    )
            elif params.search_target == SearchTarget.FILE_CONTENT:
                file_page = page.fork()
                cancelled = self._search_in_file(
                    file_path,
                    params,
                    compiled_regex,
                    snapshot.name,
                    file_page,
                    on_progress,
                    total_files,
                    index,
                    strict=detailed,
                )
                page.commit(file_page)
                if cancelled:
                    return True, file_limit_exceeded

        if file_limit_exceeded or (not detailed and total_files == params.max_files):
            logger.warning(
                "Search reached max_files=%d for snapshot %s; additional files may not have been searched.",
                params.max_files,
                snapshot.id,
            )
        return False, file_limit_exceeded

    def _matches_extension(self, file_path: Path, extensions: list[str]) -> bool:
        """Apply a case-insensitive suffix filter, including compound suffixes.

        Args:
            file_path (Path): Native candidate file path to filter, inspect or search.
            extensions (list[str]): Suffix filters, case-insensitive, with optional leading dots and compound
                suffixes; empty searches all files.

        Returns:
            bool: Whether the path matches the enabled suffix filters.
        """
        if not extensions:
            return True
        normalized = [extension.casefold() if extension.startswith(".") else f".{extension.casefold()}" for extension in extensions]
        name = file_path.name.casefold()
        return any(name.endswith(extension) for extension in normalized if extension != ".")

    def _search_in_file(
        self,
        file_path: Path,
        params: SnapshotSearchParams,
        compiled_regex: Optional[TimedPattern],
        snapshot_name: str,
        page: _ResultPage,
        on_progress: Optional[SnapshotProgressCallback],
        total_files: int,
        processed_files: int,
        *,
        strict: bool = False,
    ) -> bool:
        """Scan a file in chunks; return True when the callback cancels the snapshot.

        Args:
            file_path (Path): Native candidate file path to filter, inspect or search.
            params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
                configuration.
            compiled_regex (Optional[TimedPattern]): Compiled regex used when literal matching is disabled;
                None produces no regex matches.
            snapshot_name (str): Snapshot display label copied into each public search result.
            page (_ResultPage): Bounded result sink retaining remaining offset, limit and successful matches.
            on_progress (Optional[SnapshotProgressCallback]): Optional observer called with (filename, total_files,
                processed_files), also during chunks; only literal False cancels the current snapshot.
            total_files (int): Candidate-file count for the current snapshot, passed unchanged to search observers.
            processed_files (int): One-based index of the current candidate file, passed unchanged during its chunks.
            strict (bool): Propagate file read and match errors.

        Returns:
            bool: True only when a chunk observer returns literal False; False for normal completion, skipped
                I/O/decoding or regex timeout.

        Notes:
            File I/O/decoding failures are logged and skipped. Observer exceptions propagate unchanged. A late UTF-8
            failure retries the whole file as Windows-1252 without retaining the first attempt's page.
        """
        from pylizlib.core.os.snap.searching import SnapshotMatchPage, SnapshotTextOptions

        on_chunk = None if on_progress is None else (lambda: on_progress(file_path.name, total_files, processed_files) if on_progress else None)
        return self._text_searcher.search_file(file_path, SnapshotTextOptions(params), compiled_regex, SnapshotMatchPage(page, snapshot_name), on_chunk, strict=strict)

    def _collect_files(
        self,
        snapshot: Snapshot,
        snapshot_path: Path,
        extensions: list[str],
        max_files: int,
        *,
        strict: bool = False,
        on_progress: SnapshotProgressCallback | None = None,
    ) -> tuple[list[Path], bool]:
        """Collect no more than the configured number of searchable file paths.

        Args:
            snapshot (Snapshot): Snapshot model used or mutated by this operation; association identities are retained
                where documented.
            snapshot_path (Path): Stored snapshot directory to validate or search.
            extensions (list[str]): Suffix filters, case-insensitive, with optional leading dots and compound
                suffixes; empty searches all files.
            max_files (int): Maximum candidate paths retained for one snapshot; later candidates are not visited after
                the limit.
            strict (bool): Propagate discovery errors and reject links in the stored tree.
            on_progress (SnapshotProgressCallback | None): Optional observer notified before each association and
                periodically during its traversal. Both counters are zero until the candidate total is known.

        Returns:
            tuple[list[Path], bool]: Paths in traversal order, capped at max_files, and whether discovery was
                cancelled.
        """
        files_to_search: list[Path] = []
        for dir_assoc in snapshot.directories:
            copied_dir_path = snapshot_path.joinpath(dir_assoc.directory_name)
            if on_progress and on_progress(copied_dir_path.name, 0, 0) is False:
                return files_to_search, True
            if strict:
                entries = ((path, stat.S_ISREG(info.st_mode)) for path, info in iter_tree_entry_stats_strict(copied_dir_path))
            else:
                if not copied_dir_path.is_dir():
                    continue
                entries = ((path, path.is_file()) for path in copied_dir_path.rglob("*"))
            for index, (file_path, is_file) in enumerate(entries, 1):
                if on_progress and index % 128 == 0 and on_progress(file_path.name, 0, 0) is False:
                    return files_to_search, True
                if is_file and self._matches_extension(file_path, extensions):
                    files_to_search.append(file_path)
                    if len(files_to_search) >= max_files:
                        return files_to_search, False
        return files_to_search, False

    @staticmethod
    def _matches(
        text: str,
        params: SnapshotSearchParams,
        compiled_regex: Optional[TimedPattern],
        *,
        strict: bool = False,
    ) -> bool:
        """Match a filename using the same text and timed-regex rules as content.

        Args:
            text (str): Filename or text string to match using the selected literal/regex policy.
            params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
                configuration.
            compiled_regex (Optional[TimedPattern]): Compiled regex used when literal matching is disabled;
                None produces no regex matches.
            strict (bool): Propagate regex timeouts.

        Returns:
            bool: Whether literal substring or timed regex matching accepts the filename.
        """
        if params.query_type == QueryType.TEXT:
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
