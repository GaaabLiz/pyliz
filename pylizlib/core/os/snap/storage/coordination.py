"""Coordinate catalogue operations, observer reentry and abandoned-journal recovery."""

from __future__ import annotations

import inspect
import os
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from operator import attrgetter
from pathlib import Path
from time import sleep
from typing import Any
from weakref import WeakValueDictionary

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.locking import FileLock, FileLockBusyError
from pylizlib.core.os.snap.operation import (
    SnapshotOperationPhase,
    check_wait_cancelled,
    in_operation_callback,
    report_detail,
    report_phase,
    report_progress,
    reset_operation_feedback,
    wait_requested,
    with_operation_feedback,
    without_operation_feedback,
)

CATALOGUE_LOCK_FILENAME = ".pyliz_snapshot.lock"
CATALOGUE_RANGE_LOCK_FILENAME = ".pyliz_catalogue.lock"
_WAIT_INTERVAL_SECONDS = 0.1
_in_observer = ContextVar("snapshot_observer", default=False)


class SnapshotBusyError(RuntimeError):
    """A competing operation or observer mutation cannot safely enter this catalogue."""


@dataclass
class _CatalogueLease:
    """Retain one catalogue's in-process owner while its stable native lock is held.

    Attributes:
        root (Path): Canonical catalogue path shared by cooperating callers.
        lock (threading.RLock): Thread gate, reentrant only for the owning thread.
        depth (int): Number of nested internal calls holding this lease.
        owner (int | None): Owning thread identity, cleared on outermost context exit.
        verify_root (Callable[[Path], None] | None): Remote identity check repeated around lock acquisition and publication.
        active_journals (set[Path]): Workspaces created by this invocation and excluded from implicit recovery.
    """

    root: Path
    lock: Any = field(default_factory=threading.RLock)
    depth: int = 0
    owner: int | None = None
    verify_root: Callable[[Path], None] | None = None
    active_journals: set[Path] = field(default_factory=set)


_leases: WeakValueDictionary[str, _CatalogueLease] = WeakValueDictionary()
_leases_gate = threading.Lock()
_active_snapshot_operation: ContextVar[str | None] = ContextVar("active_snapshot_operation", default=None)
_failed_snapshot_operation: ContextVar[str | None] = ContextVar("failed_snapshot_operation", default=None)


def _reset_coordination_after_fork() -> None:
    """Discard the parent's thread leases and observer state in a forked worker.

    Returns:
        None: The child must acquire a new native catalogue lock; a parent operation cannot be reentered.
    """
    global _leases, _leases_gate
    _leases = WeakValueDictionary()
    _leases_gate = threading.Lock()
    _in_observer.set(False)
    _active_snapshot_operation.set(None)
    _failed_snapshot_operation.set(None)
    reset_operation_feedback()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_coordination_after_fork)


@contextmanager
def catalogue_access(path_catalogue: Path, *, write: bool = True, allow_unavailable: bool = False, verify_root: Callable[[Path], None] | None = None, provision: bool = False) -> Iterator[None]:
    """Hold one catalogue gate across recovery, preflight, publication and cleanup.

    Internal calls on the owning thread reuse the gate. Metadata queries from
    legacy callbacks are allowed. Observed requests wait on contention;
    legacy requests retain their immediate contention error.

    Args:
        path_catalogue (Path): Catalogue root; missing parents are created as for normal catalogue initialization.
        write (bool): True for mutations, export or backup; False only for metadata lookup and implicit recovery.
        allow_unavailable (bool): For switching away from a catalogue only. Do not create its root and retain
            the thread gate if native locking fails with a filesystem error.
        verify_root (Callable[[Path], None] | None): Optional share and catalogue-identity check before and after locking.
        provision (bool): Request creation permissions for missing sidecars during explicit initial provisioning.

    Yields:
        None: Execution under the thread gate and the native lock when the catalogue is accessible.

    Raises:
        SnapshotBusyError: Another owner is active or an observer attempts a mutation.
        OSError: Native locking is unavailable and access to the old catalogue is required.
        ValueError: The persistent sidecar is unsafe.
    """
    if in_operation_callback():
        logger.warning("Rejected snapshot catalogue access from an operation callback: %s", path_catalogue)
        raise SnapshotBusyError("Snapshot operation callbacks cannot access a catalogue.")
    if write and _in_observer.get():
        logger.warning("Rejected snapshot write from a callback observer: %s", path_catalogue)
        raise SnapshotBusyError("Snapshot callback observers cannot start a modifying operation.")
    wait = wait_requested() and not _in_observer.get()
    root = Path(path_catalogue)
    try:
        root = root.resolve(strict=False)
    except OSError as error:
        if not allow_unavailable:
            report_phase(SnapshotOperationPhase.CATALOGUE_UNAVAILABLE, detail=str(error))
            logger.exception("Could not resolve snapshot catalogue path '%s'.", root)
            raise
        logger.debug("Could not resolve previous snapshot catalogue '%s' while switching away: %s", root, error)
        root = root.absolute()
    key = os.path.normcase(str(root))
    logger.debug("Requesting snapshot catalogue access path=%s mode=%s wait=%s", root, "write" if write else "read", wait)
    with _leases_gate:
        lease = _leases.get(key)
        if lease is None:
            lease = _CatalogueLease(root)
            _leases[key] = lease
    try:
        _acquire_thread_lease(lease, wait=wait)
    except SnapshotBusyError as error:
        logger.warning("Snapshot catalogue is busy path=%s mode=%s: %s", root, "write" if write else "read", error)
        raise
    try:
        if lease.depth:
            previous_journals = lease.active_journals.copy()
            lease.depth += 1
            try:
                yield
            finally:
                lease.active_journals.intersection_update(previous_journals)
                lease.depth -= 1
            return
        check_wait_cancelled()
        with ExitStack() as resources:
            try:
                if verify_root is not None:
                    verify_root(root)
                elif not allow_unavailable:
                    root.mkdir(parents=True, exist_ok=True)
                resources.enter_context(_native_catalogue_access(root, wait=wait, verify_root=verify_root, provision=provision))
                if verify_root is not None:
                    verify_root(root)
                logger.debug("Acquired snapshot catalogue gate at '%s'.", root)
            except SnapshotBusyError as error:
                logger.warning("Snapshot catalogue is busy path=%s mode=%s: %s", root, "write" if write else "read", error)
                raise
            except OSError as error:
                if not allow_unavailable:
                    report_phase(SnapshotOperationPhase.CATALOGUE_UNAVAILABLE, detail=str(error))
                    logger.exception("Could not acquire snapshot catalogue gate path=%s mode=%s.", root, "write" if write else "read")
                    raise
                logger.debug("Cannot lock previous catalogue '%s' while switching away: %s", root, error)
            check_wait_cancelled()
            lease.owner = threading.get_ident()
            lease.verify_root = verify_root
            lease.depth = 1
            failed_token = _failed_snapshot_operation.set(None)
            try:
                report_phase(SnapshotOperationPhase.PREPARING)
                try:
                    yield
                except Exception:
                    operation = _active_snapshot_operation.get() or _failed_snapshot_operation.get()
                    if operation:
                        logger.exception(
                            "Snapshot operation failed operation=%s catalogue=%s mode=%s",
                            operation,
                            root,
                            "write" if write else "read",
                        )
                    else:
                        logger.exception("Snapshot catalogue operation failed catalogue=%s mode=%s", root, "write" if write else "read")
                    raise
                else:
                    logger.debug("Completed snapshot catalogue access path=%s mode=%s", root, "write" if write else "read")
            finally:
                lease.active_journals.clear()
                lease.depth = 0
                lease.owner = None
                lease.verify_root = None
                _failed_snapshot_operation.reset(failed_token)
    finally:
        lease.lock.release()


def _acquire_thread_lease(lease: _CatalogueLease, *, wait: bool) -> None:
    """Enter the in-process gate, checking cancellation while queued.

    Args:
        lease (_CatalogueLease): Catalogue's reentrant thread lease.
        wait (bool): Whether the caller opted into waiting.

    Returns:
        None: The caller now owns the thread gate and must release it.

    Raises:
        SnapshotBusyError: The gate is held and the caller did not opt into waiting.
    """
    if lease.lock.acquire(blocking=False):
        return
    if not wait:
        raise SnapshotBusyError(f"Snapshot catalogue '{lease.root}' is busy with another active operation.")
    logger.debug("Waiting for snapshot catalogue thread gate at '%s'.", lease.root)
    report_phase(SnapshotOperationPhase.WAITING_FOR_CATALOGUE)
    while True:
        check_wait_cancelled()
        if lease.lock.acquire(timeout=_WAIT_INTERVAL_SECONDS):
            return


@contextmanager
def _native_catalogue_access(root: Path, *, wait: bool, verify_root: Callable[[Path], None] | None = None, provision: bool = False) -> Iterator[None]:
    """Acquire both the compatibility lock and the interoperable byte-range lock.

    Args:
        root (Path): Resolved catalogue root.
        wait (bool): Whether native contention should queue the request.
        verify_root (Callable[[Path], None] | None): Optional remote-identity check around sidecar acquisition.
        provision (bool): Request creation permissions for missing sidecars during explicit provisioning.

    Yields:
        None: Both sidecars are held in a fixed order for the duration of the operation.

    Raises:
        SnapshotBusyError: Another process holds access and the caller did not opt into waiting.
        OSError: A sidecar could not be opened or safely locked.
    """
    with ExitStack() as held:
        waiting_logged = False
        while True:
            check_wait_cancelled()
            try:
                if verify_root is not None:
                    verify_root(root)
                mode = 0o660 if provision else (None if verify_root is not None else 0o600)
                held.enter_context(FileLock(root / CATALOGUE_LOCK_FILENAME, create_mode=mode))
                held.enter_context(FileLock(root / CATALOGUE_RANGE_LOCK_FILENAME, byte_range=True, create_mode=mode))
            except FileLockBusyError as error:
                held.close()
                if not wait:
                    raise SnapshotBusyError(f"Snapshot catalogue '{root}' is busy with another process.") from error
                if not waiting_logged:
                    logger.debug("Waiting for snapshot catalogue process lock at '%s'.", root)
                    waiting_logged = True
                report_phase(SnapshotOperationPhase.WAITING_FOR_CATALOGUE)
                sleep(_WAIT_INTERVAL_SECONDS)
            else:
                break
        yield


def verify_catalogue_publication() -> None:
    """Recheck the mount of any remote catalogue held by this operation.

    Returns:
        None: All current-thread remote catalogue identity checks passed.

    Raises:
        OSError: A configured share or catalogue identity is no longer available or has changed.
    """
    with _leases_gate:
        checks = [(lease.root, lease.verify_root) for lease in _leases.values() if lease.owner == threading.get_ident() and lease.verify_root]
    for root, verify in checks:
        verify(root)


def register_active_journal(workspace: Path, *, catalogue: Path | None = None) -> None:
    """Protect a local workspace from implicit recovery for the current operation's lifetime.

    Args:
        workspace (Path): Newly created or explicitly recovered workspace below a held catalogue scope.
        catalogue (Path | None): Exact catalogue scope owning the workspace; inferred from containment when omitted.

    Returns:
        None: The most specific held catalogue lease retains the workspace until the creating operation returns.
            Standalone journal fixtures outside an operation remain recoverable immediately.
    """
    workspace = Path(workspace).resolve(strict=False)
    owner = catalogue.resolve() if catalogue is not None else None
    with _leases_gate:
        candidates = [lease for lease in list(_leases.values()) if lease.owner == threading.get_ident() and (workspace.is_relative_to(lease.root) if owner is None else owner == lease.root)]
        if candidates:
            max(candidates, key=lambda lease: len(lease.root.parts)).active_journals.add(workspace)


def is_active_journal(workspace: Path) -> bool:
    """Identify a workspace owned by an operation on the current thread.

    Args:
        workspace (Path): Recovery candidate; foreign threads must acquire the catalogue gate before scanning.

    Returns:
        bool: True while a matching operation owns this exact workspace, including inside a metadata observer.
    """
    workspace = Path(workspace).resolve(strict=False)
    with _leases_gate:
        return any(lease.owner == threading.get_ident() and workspace in lease.active_journals for lease in list(_leases.values()))


def observer_callback(callback: Callable | None) -> Callable | None:
    """Mark external observer execution while preserving values and exceptions.

    Args:
        callback (Callable | None): Optional user progress or message callback.

    Returns:
        Callable | None: Equivalent callback running in a metadata-only observer context, or None.
    """
    if callback is None:
        return None

    @wraps(callback)
    def observe(*args, **kwargs):
        """Invoke the original callback and always restore the previous observer context.

        Args:
            args (tuple): Positional callback arguments retained unchanged.
            kwargs (dict): Keyword callback arguments retained unchanged.

        Returns:
            Any: Original callback return value; its exception propagates unchanged.
        """
        token = _in_observer.set(True)
        try:
            with without_operation_feedback():
                return callback(*args, **kwargs)
        finally:
            _in_observer.reset(token)

    return observe


def coordinated(scope_attribute: str) -> Callable:
    """Guard an internal operation entry point and its external observers.

    Public facades keep explicit context boundaries. Internal services also use
    this decorator so direct service calls receive the same safety guarantee.
    Only the named progress/message arguments are wrapped; copying providers,
    staging hooks and other internal collaborators keep their existing contract.

    Args:
        scope_attribute (str): Attribute path on the service yielding its catalogue root, such as
            ``storage.path_catalogue`` or ``path_catalogue``.

    Returns:
        Callable: Method decorator preserving the original signature and docstring through functools.wraps.
    """
    get_scope = attrgetter(scope_attribute)

    def decorate(method: Callable) -> Callable:
        """Bind one internal method signature and catalogue accessor.

        Args:
            method (Callable): Operation method accepting its service instance first.

        Returns:
            Callable: Guarded method with the same introspected public signature.
        """
        signature = inspect.signature(method)

        @wraps(method)
        def invoke(owner, *args, **kwargs):
            """Acquire the catalogue before invoking a service with guarded observers.

            Args:
                owner (object): Internal service holding the configured scope attribute.
                args (tuple): Operation positional arguments, bound using the original signature.
                kwargs (dict): Operation keyword arguments, bound using the original signature.

            Returns:
                Any: Original operation result; errors retain the existing operation policy.
            """
            with catalogue_access(get_scope(owner)):
                bound = signature.bind(owner, *args, **kwargs)
                storage = getattr(owner, "storage", None)
                snapshot = getattr(storage, "snapshot", None) or getattr(owner, "snapshot", None)
                snapshot_id = getattr(snapshot, "id", None)
                if snapshot_id is None:
                    snapshot_arg = bound.arguments.get("snapshot", bound.arguments.get("snap"))
                    snapshot_id = getattr(snapshot_arg, "id", snapshot_arg if isinstance(snapshot_arg, str) else None)
                if snapshot_id is None:
                    snapshot_id = bound.arguments.get("snap_id", bound.arguments.get("snapshot_id"))
                operation = method.__qualname__
                log = logger.debug if method.__name__ == "get_removable_paths" else logger.info
                operation_token = _active_snapshot_operation.set(operation)
                log("Starting snapshot operation=%s catalogue=%s snapshot=%s", operation, get_scope(owner), snapshot_id or "-")
                try:
                    for name, report in (("progress_callback", report_progress), ("message_callback", report_detail)):
                        if name in signature.parameters:
                            callback = observer_callback(bound.arguments.get(name))
                            if callback is not None or wait_requested():
                                bound.arguments[name] = with_operation_feedback(callback, report)
                    result = method(*bound.args, **bound.kwargs)
                except Exception:
                    _failed_snapshot_operation.set(operation)
                    raise
                else:
                    log("Completed snapshot operation=%s catalogue=%s snapshot=%s", operation, get_scope(owner), snapshot_id or "-")
                    return result
                finally:
                    _active_snapshot_operation.reset(operation_token)

        return invoke

    return decorate
