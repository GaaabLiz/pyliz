"""Exercise the public catalogue search entry point and its storage view."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from pylizlib.core.os.snap import (
    QueryType,
    SnapshotCatalogue,
    SnapshotOperationCancelled,
    SnapshotOperationPhase,
    SnapshotSearcher,
    SnapshotSearchParams,
    run_snapshot_operation,
)
from pylizlib.core.os.snap.storage.coordination import catalogue_access


def test_catalogue_search_agrees_with_legacy_report(snapshot_workspace):
    """Search freshly stored associations and preserve truncation and scan cancellation."""
    first = snapshot_workspace / "first"
    first.mkdir()
    added = snapshot_workspace / "added"
    added.mkdir()
    (added / "match.txt").write_text("needle\nneedle\n", encoding="utf-8")
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue")
    stale = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[first])
    catalogue.update_snapshot(stale.id, directory_paths=[first, added])

    params = SnapshotSearchParams("needle", max_results=1)
    report = catalogue.search_snapshot(stale.id, params)

    assert report == SnapshotSearcher(catalogue).search_with_report(stale, params)
    assert len(report.results) == 1 and report.result_limit_exceeded
    assert catalogue.search_snapshot(stale.id, params, on_progress=lambda *_: False).cancelled
    with pytest.raises(FileNotFoundError, match="Could not load stored snapshot"):
        catalogue.search_snapshot("absent", params)


def test_catalogue_validates_regex_before_access(snapshot_workspace):
    """Report invalid input while another owner holds the catalogue."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue")
    params = SnapshotSearchParams("(", query_type=QueryType.REGEX)

    with ThreadPoolExecutor(max_workers=1) as executor, catalogue_access(catalogue.path_catalogue):
        with pytest.raises(ValueError):
            executor.submit(catalogue.search_snapshot, "sample", params).result(timeout=5)


@pytest.mark.parametrize("cancel", [False, True])
def test_catalogue_search_waits_for_access(snapshot_workspace, cancel):
    """Report contention and honor cancellation before beginning the scan."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue")
    catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[])
    waiting = Event()
    cancelled = Event()

    def observe(update):
        if update.phase == SnapshotOperationPhase.WAITING_FOR_CATALOGUE:
            waiting.set()

    with ThreadPoolExecutor(max_workers=1) as executor:
        with catalogue_access(catalogue.path_catalogue):
            pending = executor.submit(
                run_snapshot_operation,
                lambda: catalogue.search_snapshot("sample", SnapshotSearchParams("needle")),
                on_update=observe,
                is_cancelled=cancelled.is_set,
            )
            assert waiting.wait(5)
            assert not pending.done()
            if cancel:
                cancelled.set()
                with pytest.raises(SnapshotOperationCancelled):
                    pending.result(timeout=5)
        if not cancel:
            assert pending.result(timeout=5).results == []
