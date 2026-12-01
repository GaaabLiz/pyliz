"""Report snapshot operation phases and enable cooperative catalogue waiting."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum
from time import monotonic

from pylizlib.core.log.pylizLogger import logger


class SnapshotOperationPhase(StrEnum):
    """Phases reported by library operations, independent of the UI and lock backend."""

    WAITING_FOR_CATALOGUE = "waiting_for_catalogue"
    CATALOGUE_UNAVAILABLE = "catalogue_unavailable"
    PREPARING = "preparing"
    CHECKING_JOURNAL = "checking_journal"
    RECOVERING = "recovering"
    READING = "reading"
    VALIDATING = "validating"
    COPYING = "copying"
    BACKING_UP = "backing_up"
    EXTRACTING = "extracting"
    VERIFYING = "verifying"
    SEARCHING = "searching"
    PUBLISHING = "publishing"
    ROLLING_BACK = "rolling_back"
    FINALIZING = "finalizing"
    COMPLETED = "completed"
    CANCELLED = "cancelled"
    FAILED = "failed"


@dataclass(frozen=True)
class SnapshotOperationUpdate:
    """An update emitted on the thread executing the operation.

    Attributes:
        phase (SnapshotOperationPhase): Current work or final outcome.
        progress (int | None): Percentage within the phase, or None when indeterminate.
        detail (str): Optional detail supplied by the operation, such as the current entry.
    """

    phase: SnapshotOperationPhase
    progress: int | None = None
    detail: str = ""


class SnapshotOperationCancelled(Exception):
    """The request was cancelled before entering the catalogue."""


@dataclass
class _OperationFeedback:
    """Keep observers and the last displayed update in one request's context.

    Attributes:
        on_update (Callable[[SnapshotOperationUpdate], None] | None): Optional event consumer.
        is_cancelled (Callable[[], bool] | None): Optional cancellation predicate.
        update (SnapshotOperationUpdate): Most recent phase and its progress.
    """

    on_update: Callable[[SnapshotOperationUpdate], None] | None
    is_cancelled: Callable[[], bool] | None
    update: SnapshotOperationUpdate = SnapshotOperationUpdate(SnapshotOperationPhase.PREPARING)
    _last_emission: float = 0.0
    _last_sent: SnapshotOperationUpdate | None = None

    def emit(self, update: SnapshotOperationUpdate, *, force: bool = False) -> None:
        """Deliver updates while preventing observers from reentering catalogue access.

        Args:
            update (SnapshotOperationUpdate): Immutable event sent to the consumer.
            force (bool): Emit this event even if its values match the last event.

        Returns:
            None: After notifying the observer, if supplied.
        """
        self.update = update
        if self.on_update is None or (not force and self._last_sent == update):
            return

        now = monotonic()
        previous = self._last_sent
        if not force and previous is not None and update.phase == previous.phase and update.progress == previous.progress and now - self._last_emission < 0.1:
            return

        self._last_emission = now
        self._last_sent = update
        token = _in_operation_callback.set(True)
        try:
            self.on_update(update)
        except Exception:
            logger.exception("Snapshot operation update callback failed.")
        finally:
            _in_operation_callback.reset(token)


_feedback: ContextVar[_OperationFeedback | None] = ContextVar("snapshot_operation_feedback", default=None)
_in_operation_callback = ContextVar("snapshot_operation_callback", default=False)


def run_snapshot_operation[T](
    action: Callable[[], T],
    *,
    on_update: Callable[[SnapshotOperationUpdate], None] | None = None,
    is_cancelled: Callable[[], bool] | None = None,
) -> T:
    """Run a catalogue or snapshot request with wait and feedback on the calling thread.

    Call this from a worker when running a graphical application. The wrapped
    library method owns catalogue access. Its normal response and failures are
    preserved. Cancellation is honored while waiting and before entering the
    catalogue. An operation that already entered finishes its safe work.

    Args:
        action (Callable[[], T]): Call to a snapshot operation.
        on_update (Callable[[SnapshotOperationUpdate], None] | None): Optional observer of phase and progress
            updates. Updates that only change detail may be coalesced. The observer must return promptly.
            Observer errors are logged and do not change the operation outcome.
        is_cancelled (Callable[[], bool] | None): Optional predicate tested before entry and during contention.

    Returns:
        T: The operation's original result.

    Raises:
        SnapshotOperationCancelled: The request was cancelled before entering the catalogue.
        RuntimeError: An operation feedback observer tried to start another observed operation.
    """
    if _in_operation_callback.get():
        raise RuntimeError("Snapshot operation callbacks cannot start another operation.")
    if _feedback.get() is not None:
        return action()

    feedback = _OperationFeedback(on_update, is_cancelled)
    token = _feedback.set(feedback)
    try:
        check_wait_cancelled()
        feedback.emit(feedback.update, force=True)
        result = action()
    except SnapshotOperationCancelled:
        report_phase(SnapshotOperationPhase.CANCELLED)
        raise
    except Exception as error:
        report_phase(SnapshotOperationPhase.FAILED, detail=str(error))
        raise
    else:
        if feedback.update.phase != SnapshotOperationPhase.CANCELLED:
            report_phase(SnapshotOperationPhase.COMPLETED, progress=100)
        return result
    finally:
        _feedback.reset(token)


def reset_operation_feedback() -> None:
    """Clear inherited request and observer state in a forked child.

    Returns:
        None: The child no longer participates in the parent's operation.
    """
    _feedback.set(None)
    _in_operation_callback.set(False)


@contextmanager
def without_operation_feedback() -> Iterator[None]:
    """Keep legacy observers' metadata reads out of the enclosing operation's events.

    Yields:
        None: Code runs without access to the enclosing feedback state.
    """
    token = _feedback.set(None)
    try:
        yield
    finally:
        _feedback.reset(token)


def wait_requested() -> bool:
    """Check whether the current request opted into waiting.

    Returns:
        bool: True for calls entered through run_snapshot_operation.
    """
    return _feedback.get() is not None


def in_operation_callback() -> bool:
    """Check whether the current code is delivering an event or polling cancellation.

    Returns:
        bool: True while client code is executing as an operation observer.
    """
    return _in_operation_callback.get()


def check_wait_cancelled() -> None:
    """Raise if the current request was cancelled before entering the catalogue.

    Returns:
        None: The request remains active.

    Raises:
        SnapshotOperationCancelled: The cancellation predicate returned True.
    """
    feedback = _feedback.get()
    if feedback is not None and feedback.is_cancelled is not None:
        token = _in_operation_callback.set(True)
        try:
            cancelled = feedback.is_cancelled()
        finally:
            _in_operation_callback.reset(token)
        if cancelled:
            logger.info("Snapshot operation cancelled before catalogue entry.")
            raise SnapshotOperationCancelled("The snapshot operation was cancelled before accessing the catalogue.")


def report_phase(phase: SnapshotOperationPhase, *, progress: int | None = None, detail: str = "") -> None:
    """Report a phase change, resetting the previous phase's progress.

    Args:
        phase (SnapshotOperationPhase): Phase now active.
        progress (int | None): Optional initial percentage within that phase.
        detail (str): Optional detail to show with the phase.

    Returns:
        None: After dispatching to the current observer, if present.
    """
    feedback = _feedback.get()
    if feedback is not None:
        feedback.emit(SnapshotOperationUpdate(phase, progress, detail))


def report_journal_check() -> None:
    """Report the initial check once even if nested calls scan additional scopes.

    Returns:
        None: After any initial check event has been sent.
    """
    feedback = _feedback.get()
    if feedback is not None and feedback.update.phase == SnapshotOperationPhase.PREPARING:
        report_phase(SnapshotOperationPhase.CHECKING_JOURNAL)


def report_progress(progress: int) -> None:
    """Report measurable progress in the current phase.

    Args:
        progress (int): Percentage within the current phase.

    Returns:
        None: After notifying the current observer, if present.
    """
    feedback = _feedback.get()
    if feedback is not None:
        feedback.emit(SnapshotOperationUpdate(feedback.update.phase, progress, feedback.update.detail))


def report_detail(detail: str) -> None:
    """Report activity within the current phase.

    Args:
        detail (str): Current activity or entry name.

    Returns:
        None: After notifying the current observer, if present.
    """
    feedback = _feedback.get()
    if feedback is not None:
        feedback.emit(SnapshotOperationUpdate(feedback.update.phase, feedback.update.progress, detail))


def with_operation_feedback[T](callback: Callable[[T], None] | None, report: Callable[[T], None]) -> Callable[[T], None] | None:
    """Feed existing progress or message reports to the optional operation observer.

    Args:
        callback (Callable[[T], None] | None): Existing observer whose behavior is preserved.
        report (Callable[[T], None]): Adapter to structured feedback.

    Returns:
        Callable[[T], None] | None: Observer to give the operation, if needed.
    """
    feedback = _feedback.get()
    if feedback is None or feedback.on_update is None:
        return callback
    if callback is None:
        return report

    def notify(value: T) -> None:
        """Send a value to both existing and structured observers.

        Args:
            value (T): Existing progress or message value.

        Returns:
            None: Both observers were called.
        """
        report(value)
        callback(value)

    return notify
