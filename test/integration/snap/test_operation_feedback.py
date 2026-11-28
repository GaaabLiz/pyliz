"""Exercise observed operations at real catalogue access boundaries."""

import multiprocessing
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from unittest.mock import patch

import pytest

from pylizlib.core.os.filesystem.locking import FileLock
from pylizlib.core.os.snap import (
    SnapshotBusyError,
    SnapshotCatalogue,
    SnapshotOperationCancelled,
    SnapshotOperationPhase,
    SnapshotOperationUpdate,
    SnapshotSettings,
    run_snapshot_operation,
)
from pylizlib.core.os.snap.storage.coordination import catalogue_access

Phase = SnapshotOperationPhase


def _hold_catalogue(path: Path, entered, release) -> None:
    """Hold the real sidecar in another process until the test releases it."""
    with catalogue_access(path):
        entered.set()
        if not release.wait(20):
            raise TimeoutError("Test did not release the catalogue.")


@pytest.mark.parametrize("cancel", [False, True])
def test_wait_for_another_process_before_creating_snapshot(snapshot_workspace: Path, cancel: bool) -> None:
    """Queued creation starts after release and cancellation leaves the catalogue untouched."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    context = multiprocessing.get_context("spawn")
    entered, release = context.Event(), context.Event()
    holder = context.Process(target=_hold_catalogue, args=(catalogue.path_catalogue, entered, release))
    waiting, cancellation = Event(), Event()
    phases = []

    def observe(update: SnapshotOperationUpdate) -> None:
        """Signal the wait without invoking other catalogue methods."""
        phases.append(update.phase)
        if update.phase == Phase.WAITING_FOR_CATALOGUE:
            waiting.set()

    def create():
        """Create an actual snapshot through the observed API."""
        return run_snapshot_operation(
            lambda: catalogue.create_snapshot(snap_id="waiting", name="Waiting", directory_paths=[]),
            on_update=observe,
            is_cancelled=cancellation.is_set,
        )

    holder.start()
    try:
        assert entered.wait(10)
        with ThreadPoolExecutor(max_workers=1) as worker:
            future = worker.submit(create)
            try:
                assert waiting.wait(10)
                assert not future.done()
                assert not (catalogue.path_catalogue / "waiting").exists()
                if cancel:
                    cancellation.set()
                    with pytest.raises(SnapshotOperationCancelled):
                        future.result(timeout=5)
                else:
                    release.set()
                    assert future.result(timeout=10).id == "waiting"
            finally:
                release.set()
    finally:
        release.set()
        holder.join(10)
        if holder.is_alive():
            holder.terminate()
            holder.join(5)
    assert holder.exitcode == 0
    assert phases.count(Phase.WAITING_FOR_CATALOGUE) == 1
    assert phases[-1] == (Phase.CANCELLED if cancel else Phase.COMPLETED)
    assert catalogue.exists("waiting") is (not cancel)


def test_overview_holds_one_gate_during_dashboard_read(snapshot_workspace: Path) -> None:
    """A second thread waits even after the first read has loaded snapshot metadata."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    other = SnapshotCatalogue(catalogue.path_catalogue, SnapshotSettings())
    waiting = Event()
    statistics = catalogue.get_statistics

    def observe(update: SnapshotOperationUpdate) -> None:
        """Record that the contender is blocked by the overview."""
        if update.phase == Phase.WAITING_FOR_CATALOGUE:
            waiting.set()

    with ThreadPoolExecutor(max_workers=1) as worker:
        pending_write = None

        def read_statistics(**kwargs):
            """Submit a write between the overview's metadata and statistics reads."""
            nonlocal pending_write
            pending_write = worker.submit(
                run_snapshot_operation,
                lambda: other.create_snapshot(snap_id="new", name="New", directory_paths=[]),
                on_update=observe,
            )
            assert waiting.wait(5)
            assert not pending_write.done()
            return statistics(**kwargs)

        with patch.object(catalogue, "get_statistics", side_effect=read_statistics):
            overview = run_snapshot_operation(catalogue.get_overview)
        assert pending_write.result(timeout=5).id == "new"
    assert overview.snapshots == []
    assert overview.statistics.snapshot_count == 0
    assert overview.backup_count == 0


def test_installation_feedback_tracks_actual_copy_and_commit(snapshot_workspace: Path) -> None:
    """Capture installation phases, measured copy progress and the published backup."""
    settings = SnapshotSettings(backup_path=snapshot_workspace / "backups", backup_pre_install=True)
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", settings)
    target = snapshot_workspace / "target"
    target.mkdir()
    file = target / "data.txt"
    file.write_text("captured", encoding="utf-8")
    snapshot = catalogue.create_snapshot(snap_id="sample", name="Sample", directory_paths=[target])
    file.write_text("local", encoding="utf-8")
    confirmed = catalogue.get_installation_plan(snapshot.id, clear_destination=True)
    events = []
    callback_errors = []

    def observe(update: SnapshotOperationUpdate) -> None:
        """A UI observer may log feedback but cannot start another catalogue request."""
        events.append(update)
        if update.phase == Phase.CHECKING_JOURNAL:
            with pytest.raises(SnapshotBusyError) as error:
                catalogue.get_all()
            callback_errors.append(error.value)

    result = run_snapshot_operation(
        lambda: catalogue.install_with_result(snapshot.id, expected_plan=confirmed),
        on_update=observe,
    )

    phases = [event.phase for event in events]
    order = [
        Phase.CHECKING_JOURNAL,
        Phase.VALIDATING,
        Phase.COPYING,
        Phase.BACKING_UP,
        Phase.PUBLISHING,
        Phase.FINALIZING,
        Phase.COMPLETED,
    ]
    assert [phases.index(phase) for phase in order] == sorted(phases.index(phase) for phase in order)
    assert any(event.phase == Phase.COPYING and event.progress == 100 for event in events)
    assert callback_errors
    assert result.backup_path.is_file()
    assert file.read_text(encoding="utf-8") == "captured"


def test_confirmed_edit_rechecks_changed_fields(snapshot_workspace: Path) -> None:
    """Preserve edits to unrelated fields and reject a conflicting confirmed edit."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    initial = catalogue.create_snapshot(snap_id="sample", name="Initial", directory_paths=[])
    catalogue.update_snapshot(initial.id, name="Edited elsewhere")

    updated = catalogue.update_snapshot_with_result(initial.id, expected_snapshot=initial, desc="Edited here")
    assert updated.snapshot.name == "Edited elsewhere"
    assert updated.snapshot.desc == "Edited here"
    with pytest.raises(ValueError, match="changed in another instance"):
        catalogue.update_snapshot_with_result(initial.id, expected_snapshot=initial, name="Conflicting name")
    assert catalogue.get_by_id(initial.id).name == "Edited elsewhere"


def test_access_failure_is_distinct_from_contention(snapshot_workspace: Path) -> None:
    """A failed filesystem lock reports an error and leaves the catalogue alone."""
    catalogue = SnapshotCatalogue(snapshot_workspace / "catalogue", SnapshotSettings())
    events = []
    with patch.object(FileLock, "_acquire", side_effect=OSError("Share unavailable")) as acquire:
        with pytest.raises(OSError, match="Share unavailable"):
            run_snapshot_operation(catalogue.get_all, on_update=events.append)

    assert acquire.call_count == 1
    assert [event.phase for event in events] == [Phase.PREPARING, Phase.CATALOGUE_UNAVAILABLE, Phase.FAILED]
