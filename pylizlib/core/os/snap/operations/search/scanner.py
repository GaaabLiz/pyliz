"""Scan the candidates of a resolved snapshot into a shared result page."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from pylizlib.core.data.text.models import TimedPattern
from pylizlib.core.data.text.results import ResultPage
from pylizlib.core.data.text.search import TextFileSearcher
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.callbacks import SnapshotProgressCallback
from pylizlib.core.os.snap.domain import Snapshot
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.search.candidates import collect_snapshot_files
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
        return SnapshotScanStatus(cancelled=True)
    file_limit_exceeded = len(files_to_search) > params.max_files
    if file_limit_exceeded:
        files_to_search.pop()
    total_files = len(files_to_search)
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
