"""Execute snapshot search requests against a supplied storage view."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path

from pylizlib.core.data.text.results import ResultPage
from pylizlib.core.data.text.search import TextFileSearcher
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.callbacks import SnapshotProgressCallback
from pylizlib.core.os.snap.domain import Snapshot
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.search.matching import DETECTION_SAMPLE_BYTES, compile_snapshot_regex
from pylizlib.core.os.snap.operations.search.scanner import scan_snapshot_path
from pylizlib.core.os.snap.searcher import QueryType, SnapshotSearchParams, SnapshotSearchReport, SnapshotSearchResult
from pylizlib.core.os.snap.storage.coordination import observer_callback


class SnapshotSearchService:
    """Coordinate candidate discovery, bounded scans and result pages."""

    def __init__(
        self,
        get_path: Callable[[Snapshot], Path | None],
        catalogue_read: Callable[[], AbstractContextManager[None]],
        *,
        load_snapshot: Callable[[str], Snapshot | None] | None = None,
        text_searcher: TextFileSearcher | None = None,
    ):
        """Bind the storage capabilities of a search caller.

        Args:
            get_path (Callable): Resolve the stored directory for a snapshot.
            catalogue_read (Callable): Hold access for the entire scan when the source supports it.
            load_snapshot (Callable | None): Reload the current snapshot for a detailed search.
            text_searcher (TextFileSearcher | None): Text reader supplied by the public search adapter.

        Returns:
            None: Search dependencies are ready to use.
        """
        self._get_path = get_path
        self._catalogue_read = catalogue_read
        self._load_snapshot = load_snapshot
        self._text_searcher = TextFileSearcher(DETECTION_SAMPLE_BYTES) if text_searcher is None else text_searcher

    def search(self, snapshot: Snapshot, params: SnapshotSearchParams, on_progress: SnapshotProgressCallback | None) -> list[SnapshotSearchResult]:
        """Read one legacy page with per-file failure tolerance.

        Args:
            snapshot (Snapshot): Model identifying the stored contents.
            params (SnapshotSearchParams): Query and page limits.
            on_progress (SnapshotProgressCallback | None): Observer for discovery and scan progress.

        Returns:
            list[SnapshotSearchResult]: Matches in traversal order.
        """
        page = self._new_page(params)
        compiled_regex = compile_snapshot_regex(params)
        if params.query_type == QueryType.REGEX and compiled_regex is None:
            return page.results

        with self._catalogue_read():
            snapshot_path = self._get_path(snapshot)
            status = scan_snapshot_path(self._text_searcher, snapshot, snapshot_path, params, compiled_regex, observer_callback(on_progress), page)
            if status.cancelled:
                report_phase(SnapshotOperationPhase.CANCELLED)
        logger.debug("Finished snapshot search snapshot=%s results=%s", snapshot.id, len(page.results))
        return page.results

    def search_with_report(self, snapshot: Snapshot | str, params: SnapshotSearchParams, on_progress: SnapshotProgressCallback | None) -> SnapshotSearchReport:
        """Resolve and scan the current snapshot under a single storage view.

        Args:
            snapshot (Snapshot | str): Snapshot model or ID to resolve.
            params (SnapshotSearchParams): Query, encoding and page limits.
            on_progress (SnapshotProgressCallback | None): Observer that may cancel discovery or scanning.

        Returns:
            SnapshotSearchReport: Page with cancellation and limit status.
        """
        pattern = compile_snapshot_regex(params, raise_invalid=True)
        with self._catalogue_read():
            if self._load_snapshot is not None:
                snap_id = snapshot.id if isinstance(snapshot, Snapshot) else snapshot
                stored = self._load_snapshot(snap_id)
                if stored is None:
                    raise FileNotFoundError(f"Could not load stored snapshot '{snap_id}'.")
                snapshot = stored
            if isinstance(snapshot, str):
                raise TypeError("Searching by ID requires a snapshot lookup.")
            snapshot_path = self._get_path(snapshot)

            # Allow one extra match to distinguish a full page from a truncated one.
            page = ResultPage(params.result_offset, params.max_results + 1)
            status = scan_snapshot_path(self._text_searcher, snapshot, snapshot_path, params, pattern, observer_callback(on_progress), page, detailed=True)
        if status.cancelled:
            report_phase(SnapshotOperationPhase.CANCELLED)
        return SnapshotSearchReport(page.results[: params.max_results], status.cancelled, page.full, status.file_limit_exceeded)

    def search_list(self, snapshots: list[Snapshot], params: SnapshotSearchParams, on_progress: SnapshotProgressCallback | None) -> list[SnapshotSearchResult]:
        """Share a legacy result page across the supplied snapshots.

        Args:
            snapshots (list[Snapshot]): Already loaded models in search order.
            params (SnapshotSearchParams): Query, encoding and page limits.
            on_progress (SnapshotProgressCallback | None): Observer for each snapshot scan.

        Returns:
            list[SnapshotSearchResult]: One page in traversal order.
        """
        page = self._new_page(params)
        compiled_regex = compile_snapshot_regex(params)
        if params.query_type == QueryType.REGEX and compiled_regex is None:
            return page.results

        callback = observer_callback(on_progress)
        with self._catalogue_read():
            for snapshot in snapshots:
                if page.full:
                    break
                snapshot_path = self._get_path(snapshot)
                scan_snapshot_path(self._text_searcher, snapshot, snapshot_path, params, compiled_regex, callback, page)
        return page.results

    @staticmethod
    def _new_page(params: SnapshotSearchParams) -> ResultPage[SnapshotSearchResult]:
        """Create a result page using the caller's pagination limits.

        Args:
            params (SnapshotSearchParams): Query, encoding and resource limits; the search observes this live
                configuration.

        Returns:
            ResultPage[SnapshotSearchResult]: Empty page initialized with the requested global offset and limit.
        """
        return ResultPage(params.result_offset, params.max_results)
