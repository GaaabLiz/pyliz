"""Complete or roll back journaled edits with overlapping association names."""

from __future__ import annotations

from pathlib import Path

from pylizlib.core.os.filesystem.durability import rename_and_sync
from pylizlib.core.os.filesystem.entries import entry_exists
from pylizlib.core.os.filesystem.entries import entry_exists as _lexists
from pylizlib.core.os.filesystem.tree import is_link_or_junction
from pylizlib.core.os.snap.domain import validate_directory_component
from pylizlib.core.os.snap.storage.journal.metadata import _publish_new_metadata, _restore_old_metadata, _validate_metadata_paths
from pylizlib.core.os.snap.storage.journal.record import SnapshotTransactionJournal, TransactionRecoveryError


def _recover_edit(journal: SnapshotTransactionJournal, state: str, data: dict, storage) -> None:
    """Recover association renames/additions/removals from stable relative names.

    Args:
        journal (SnapshotTransactionJournal): Live journal owning the workspace, durable state and cleanup.
        state (str): Known recovery decision name; no additional transition graph is imposed.
        data (dict): Operation-specific payload, validated before destructive recovery actions.
        storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
            using snapshot metadata.

    Returns:
        None: No return value; failure handling follows this operation's contract.

    Raises:
        TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
            is retained.
    """
    root = storage.path_snapshot.resolve(strict=False)
    _validate_edit(data, storage, journal.workspace)

    # Rollback owns separate durable phases so an interrupted rollback can itself be resumed.
    if state in {"prepared", "rollback_decided"}:
        EditRollback(journal, storage).run()
        return

    # A durable commit decision completes publications instead of restoring old names.
    if state in {"commit_decided", "committed"}:
        if data.get("rollback_phase") not in {None, "not_started"}:
            raise TransactionRecoveryError("Edit commit decision conflicts with recorded rollback progress.")
        if state == "commit_decided":
            _complete_edit_directories(journal, data, root)
            _publish_new_metadata(journal, data, storage)
            journal.set_state("committed")
        else:
            for item in [*data.get("moves", []), *data.get("additions", [])]:
                target_name = item.get("target")
                if target_name is not None and not _lexists(root / target_name):
                    raise TransactionRecoveryError(f"Committed edit target '{target_name}' is missing.")
        journal.cleanup()


def _validate_edit(data: dict, storage, workspace: Path) -> None:
    """Constrain edit paths to single children of this snapshot and its workspace.

    Args:
        data (dict): Operation-specific payload, validated before destructive recovery actions.
        storage (SnapshotStorage | None): Snapshot model, layout and metadata adapter; required for operations
            using snapshot metadata.
        workspace (Path): Private transaction workspace containing staged metadata and relative edit names.

    Returns:
        None: No return value; failure handling follows this operation's contract.

    Raises:
        TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
            is retained.
    """
    moves = data.get("moves")
    additions = data.get("additions")
    if not isinstance(moves, list) or not isinstance(additions, list):
        raise TransactionRecoveryError("Edit journal moves and additions must be lists.")
    if data.get("phase") not in {"staging", "publishing"}:
        raise TransactionRecoveryError("Edit journal has an invalid phase.")
    progress = data.get("rollback_phase")
    if progress is not None and (not isinstance(progress, str) or progress not in EDIT_ROLLBACK_PHASES):
        raise TransactionRecoveryError("Edit journal has an invalid rollback phase.")
    validator = EditRecordValidator(workspace)

    for move in moves:
        validator.validate_item(move, is_addition=False)
    for addition in additions:
        validator.validate_item(addition, is_addition=True)
    _validate_metadata_paths(data, storage, workspace)


def _complete_edit_directories(journal: SnapshotTransactionJournal, data: dict, root: Path) -> None:
    """Finish all rename and addition publications after commit was decided.

    Args:
        journal (SnapshotTransactionJournal): Live journal owning the workspace, durable state and cleanup.
        data (dict): Operation-specific payload, validated before destructive recovery actions.
        root (Path): Resolved snapshot directory containing the association entries.

    Returns:
        None: No return value; failure handling follows this operation's contract.

    Raises:
        TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
            is retained.
    """
    for move in data.get("moves", []):
        target_name = move.get("target")
        if target_name is None:
            if not _lexists(journal.workspace / move["staged"]):
                raise TransactionRecoveryError(f"Removed directory '{move['source']}' has no recoverable copy.")
            continue
        staged = journal.workspace / move["staged"]
        target = root / target_name
        if _lexists(target):
            if _lexists(staged):
                raise TransactionRecoveryError(f"Both staged and published edit data exist for '{target}'.")
        elif _lexists(staged):
            rename_and_sync(staged, target)
        else:
            raise TransactionRecoveryError(f"Neither staged nor published edit data exists for '{target}'.")
    for addition in data.get("additions", []):
        staged = journal.workspace / addition["staged"]
        target = root / addition["target"]
        if _lexists(staged):
            if _lexists(target):
                raise TransactionRecoveryError(f"Unexpected addition destination while completing '{target}'.")
            rename_and_sync(staged, target)
        elif not _lexists(target):
            raise TransactionRecoveryError(f"Neither staged nor published addition exists for '{target}'.")


class EditRecordValidator:
    """Own duplicate-name sets for one edit plan instead of capturing mutable closures.

    Attributes:
        workspace (Path): Private transaction directory owning staged metadata and relative edit entries.
        seen_sources (set[str]): Source basenames claimed by this one edit-validation attempt.
        seen_targets (set[str]): Destination basenames claimed by this one edit-validation attempt.
        seen_staged (set[str]): Workspace staging basenames claimed by this one edit-validation attempt.

    Notes:
        Use one instance per edit plan and discard it after validation failure. Claimed-name sets can already
        contain earlier entries, preserving the original sequential validation order.
    """

    def __init__(self, workspace: Path):
        """Bind the workspace and start independent source/target/staging identity sets.

        Args:
            workspace (Path): Private transaction directory owning staged metadata and relative edit entries.

        Returns:
            None: No return value.
        """
        self.workspace = workspace
        self.seen_sources = set()
        self.seen_targets = set()
        self.seen_staged = set()

    def validate_item(self, item: dict, *, is_addition: bool) -> None:
        """Validate one persisted edit record before any recovery rename.

        Args:
            item (dict): One edit record, using relative source, target and staging basenames.
            is_addition (bool): True for an addition without a source; False for a move or removal.

        Returns:
            None: No return value; failure handling follows this operation's contract.

        Raises:
            TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
                is retained.
        """
        if not isinstance(item, dict):
            raise TransactionRecoveryError("Edit journal entry must be an object.")
        if not is_addition:
            source = validate_directory_component(item.get("source"), "edit transaction source")
            if source in self.seen_sources:
                raise TransactionRecoveryError("Edit journal contains duplicate source names.")
            self.seen_sources.add(source)
            if "target" not in item or (item["target"] is not None and not isinstance(item["target"], str)):
                raise TransactionRecoveryError("Edit journal move target must be a string or null.")
        elif not isinstance(item.get("target"), str):
            raise TransactionRecoveryError("Edit journal addition must have a target name.")
        if is_addition and "source" in item:
            raise TransactionRecoveryError("Edit journal addition cannot contain a source name.")
        for key in ("target",) if is_addition else ("source", "target"):
            if item.get(key) is not None:
                validate_directory_component(item[key], f"edit transaction {key}")
        if item.get("target") is not None:
            target = item["target"]
            if target in self.seen_targets:
                raise TransactionRecoveryError("Edit journal contains duplicate destination names.")
            self.seen_targets.add(target)
        staged = validate_directory_component(item.get("staged"), "edit transaction staging name")
        if staged in self.seen_staged:
            raise TransactionRecoveryError("Edit journal contains duplicate staging names.")
        self.seen_staged.add(staged)
        if (self.workspace / staged).parent.resolve(strict=False) != self.workspace.resolve(strict=False):
            raise TransactionRecoveryError("Edit staging path escaped its workspace.")


EDIT_ROLLBACK_PHASES = {"not_started", "parking", "restoring", "restored"}


class EditRollback:
    """Keep rollback progress durable before restoring names or deleting staging.

    Attributes:
        journal (SnapshotTransactionJournal): Workspace and persisted edit intent, upgraded to v2 before rollback.
        storage (SnapshotStorage): Live snapshot model and its protected metadata adapter.
        data (dict): Operation payload retained by reference, including original phase and rollback progress.
        root (Path): Resolved stored snapshot directory containing old and published association names.
    """

    def __init__(self, journal: SnapshotTransactionJournal, storage):
        """Bind one validated edit journal and its current snapshot context.

        Args:
            journal (SnapshotTransactionJournal): Validated prepared or rollback-decided edit journal.
            storage (SnapshotStorage): Snapshot context used to restore old JSON and directory names.

        Returns:
            None: Construction performs no writes or directory moves.
        """
        self.journal = journal
        self.storage = storage
        self.data = journal.payload["payload"]
        self.root = storage.path_snapshot.resolve(strict=False)

    def run(self) -> None:
        """Park new targets, restore originals, persist completion, then clean up.

        Returns:
            None: Every original name and required old metadata is restored before disposable staging is removed.

        Raises:
            TransactionRecoveryError: Legacy progress or entry identity is ambiguous; every remaining copy and
                journal is retained.
            OSError: Persistence, rename or cleanup fails; the recorded phase permits another recovery attempt.
        """
        phase = self.data.get("rollback_phase")
        if phase is None:
            self._check_legacy_progress()
            phase = "not_started"

        # Re-persist even an existing marker: a previous failed write may have changed this live object only.
        if self.journal.payload["version"] == 1:
            self.journal.payload["version"] = 2
        self.journal.update_payload(rollback_phase=phase)
        if phase == "not_started":
            self.journal.update_payload(rollback_phase="parking")
            phase = "parking"
        if phase == "parking":
            self._park_published_targets()

            # No old name is restored until every published target has been parked durably.
            self.journal.update_payload(rollback_phase="restoring")
            phase = "restoring"
        if phase == "restoring":
            self._restore_originals()
            if self.journal.payload["state"] == "rollback_decided":
                _restore_old_metadata(self.journal, self.data, self.storage)

            # Cleanup may remove metadata copies and additions; later replay must never park old sources again.
            self.journal.update_payload(rollback_phase="restored")
        self._assert_originals_present()
        self.journal.cleanup()

    def _check_legacy_progress(self) -> None:
        """Stop rather than guess when an older overlapping rollback may already have restored names.

        Returns:
            None: Legacy names are disjoint, original staging has not been consumed, or publication never started.

        Raises:
            TransactionRecoveryError: Overlapping publishing names lack enough durable progress information.
        """
        if self.data["phase"] != "publishing":
            return
        sources = {Path(move["source"]) for move in self.data["moves"]}
        reused = any(move["target"] is not None and Path(move["target"]) in sources and move["target"] != move["source"] for move in self.data["moves"])
        reused = reused or any(Path(addition["target"]) in sources for addition in self.data["additions"])
        all_originals_staged = all(entry_exists(self.journal.workspace / move["staged"]) for move in self.data["moves"])
        if reused and not all_originals_staged:
            raise TransactionRecoveryError("Legacy overlapping edit journal has ambiguous rollback progress; journal and all remaining copies were retained.")

    def _park_published_targets(self) -> None:
        """Move every published target back to its unique slot before restoring any original name.

        Returns:
            None: Published targets are parked, or the original edit never left its staging phase.

        Raises:
            TransactionRecoveryError: Both the target and its private slot exist, so their ownership is ambiguous.
            OSError: A rename or parent-directory flush fails.
        """
        if self.data["phase"] != "publishing":
            return
        entries = [*reversed(self.data["additions"]), *reversed(self.data["moves"])]
        for item in entries:
            target_name = item.get("target")
            if target_name is None:
                continue
            target = self.root / target_name
            staged = self.journal.workspace / item["staged"]
            if entry_exists(target):
                if entry_exists(staged):
                    raise TransactionRecoveryError(f"Both staged and published rollback copies exist for '{target}'.")
                rename_and_sync(target, staged)

    def _restore_originals(self) -> None:
        """Restore or recognize each original, refusing to discard conflicting copies.

        Returns:
            None: Every original is restored or was already restored by an earlier recovery attempt.

        Raises:
            TransactionRecoveryError: Both copies or neither copy exist for an original name.
            OSError: A rename or parent-directory flush fails.
        """
        for item in self.data["moves"]:
            source = self.root / item["source"]
            staged = self.journal.workspace / item["staged"]
            if entry_exists(source) == entry_exists(staged):
                raise TransactionRecoveryError(f"Cannot determine the original rollback copy for '{source}'; remaining data was retained.")
        for item in reversed(self.data["moves"]):
            source = self.root / item["source"]
            staged = self.journal.workspace / item["staged"]
            if entry_exists(staged):
                if entry_exists(source):
                    raise TransactionRecoveryError(f"Rollback source '{source}' appeared before restoration.")
                rename_and_sync(staged, source)

    def _assert_originals_present(self) -> None:
        """Require every restored old association before removing its recovery workspace.

        Returns:
            None: All old association roots are real directories.

        Raises:
            TransactionRecoveryError: A restored source is absent, linked or no longer a real directory.
        """
        for move in self.data["moves"]:
            source = self.root / move["source"]
            if not source.is_dir() or is_link_or_junction(source):
                raise TransactionRecoveryError(f"Restored original '{source}' is not a real directory; recovery workspace was retained.")
