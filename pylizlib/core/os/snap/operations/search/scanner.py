"""Discover and scan snapshot files into a shared result page."""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pylizlib.core.data.text.models import TimedPattern
from pylizlib.core.data.text.results import ResultPage
from pylizlib.core.data.text.search import TextFileSearcher
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.tree import iter_tree_entry_stats_strict
from pylizlib.core.os.snap.callbacks import SnapshotProgressCallback
from pylizlib.core.os.snap.domain import Snapshot
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.search.matching import matches_snapshot_filename, search_snapshot_file

if TYPE_CHECKING:
    from pylizlib.core.os.snap.searcher import SnapshotSearchParams, SnapshotSearchResult


@dataclass(frozen=True)
class SnapshotScanStatus:
    """Describe how scanning this snapshot ended.

    Attributes:
        cancelled (bool): A search observer returned literal False.
        file_limit_exceeded (bool): Discovery found a candidate beyond the requested limit.
    """

    cancelled: bool = False
    file_limit_exceeded: bool = False


def scan_snapshot_path(
    text_searcher: TextFileSearcher,
    snapshot: Snapshot,
    snapshot_path: Path | None,
    params: SnapshotSearchParams,
    compiled_regex: TimedPattern | None,
    on_progress: SnapshotProgressCallback | None,
    page: ResultPage[SnapshotSearchResult],
    *,
    detailed: bool = False,
) -> SnapshotScanStatus:
    """Discover and scan candidates while the caller holds catalogue access.

    Args:
        text_searcher (TextFileSearcher): Engine for matching decoded file content.
        snapshot (Snapshot): Snapshot whose associations are searched.
        snapshot_path (Path | None): Resolved directory containing the snapshot.
        params (SnapshotSearchParams): Live query, extension filters and limits.
        compiled_regex (TimedPattern | None): Compiled pattern for regular-expression matching.
        on_progress (SnapshotProgressCallback | None): Observer whose literal False cancels this snapshot.
        page (ResultPage[SnapshotSearchResult]): Page shared across calls for the same search.
        detailed (bool): Look for an extra candidate and propagate scan errors.

    Returns:
        SnapshotScanStatus: Cancellation and candidate limit status for this snapshot.
    """
    from pylizlib.core.os.snap.searcher import SearchTarget, SnapshotSearchResult

    if page.full:
        return SnapshotScanStatus()
    if not snapshot_path or not snapshot_path.is_dir():
        message = f"Snapshot path '{snapshot_path}' for snapshot id '{snapshot.id}' does not exist or is not a directory."
        if detailed:
            raise FileNotFoundError(message)
        logger.warning(message)
        return SnapshotScanStatus()

    report_phase(SnapshotOperationPhase.SEARCHING, detail=snapshot.name)
    files_to_search, cancelled = collect_snapshot_files(
        snapshot,
        snapshot_path,
        params.extensions,
        params.max_files + int(detailed),
        strict=detailed,
        on_progress=on_progress if detailed else None,
    )
    if cancelled:
        logger.info("Snapshot search cancelled during discovery snapshot=%s", snapshot.id)
        return SnapshotScanStatus(cancelled=True)
    file_limit_exceeded = len(files_to_search) > params.max_files
    if file_limit_exceeded:
        files_to_search.pop()
    total_files = len(files_to_search)
    logger.debug(
        "Snapshot search candidates snapshot=%s files=%s max_files=%s target=%s",
        snapshot.id,
        total_files,
        params.max_files,
        params.search_target.value,
    )
    for index, file_path in enumerate(files_to_search, 1):
        if page.full:
            break
        report_phase(SnapshotOperationPhase.SEARCHING, progress=100 * (index - 1) // total_files, detail=file_path.name)
        if on_progress and on_progress(file_path.name, total_files, index) is False:
            return SnapshotScanStatus(cancelled=True, file_limit_exceeded=file_limit_exceeded)

        if params.search_target == SearchTarget.FILE_NAME:
            if matches_snapshot_filename(file_path.name, params, compiled_regex, strict=detailed):
                page.add(
                    SnapshotSearchResult(
                        file_path=file_path,
                        searched_text=params.query,
                        snapshot_name=snapshot.name,
                    )
                )
        elif params.search_target == SearchTarget.FILE_CONTENT:
            file_page = page.fork()
            cancelled = search_snapshot_file(
                text_searcher,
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
                return SnapshotScanStatus(cancelled=True, file_limit_exceeded=file_limit_exceeded)

    if file_limit_exceeded or (not detailed and total_files == params.max_files):
        logger.warning(
            "Search reached max_files=%d for snapshot %s; additional files may not have been searched.",
            params.max_files,
            snapshot.id,
        )
    return SnapshotScanStatus(file_limit_exceeded=file_limit_exceeded)


def _matches_extension(file_path: Path, extensions: list[str]) -> bool:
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


def collect_snapshot_files(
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
            if is_file and _matches_extension(file_path, extensions):
                files_to_search.append(file_path)
                if len(files_to_search) >= max_files:
                    return files_to_search, False
    return files_to_search, False
