"""Validate and recover directory replacements with operation-specific boundaries."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.entries import remove_entry as _remove_path
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.domain import validate_directory_component
from pylizlib.core.os.snap.storage.install_registry import InstalledCopy, InstalledCopyRegistry
from pylizlib.core.os.snap.storage.journal.install_completion import complete_local_install
from pylizlib.core.os.snap.storage.journal.metadata import _publish_new_metadata, _restore_old_metadata, _validate_metadata_paths
from pylizlib.core.os.snap.storage.journal.record import SnapshotTransactionJournal, TransactionRecoveryError
from pylizlib.core.os.snap.storage.journal.swaps import ReplacementSwap, rollback_replacements
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.tree import is_link_or_junction


def _assert_recovery_parents(*paths: Path) -> None:
    """Refuse recovery through parent links while retaining every recoverable entry.

    Args:
        *paths (Path): Journal entries whose lexical parents must remain real paths. Leaf links are not followed
            by entry removal or rename and may represent a recoverable old entry.

    Returns:
        None: When all parent paths can be inspected without a link component.

    Raises:
        TransactionRecoveryError: A parent is linked or cannot be inspected safely; the journal remains intact.
    """
    try:
        for path in paths:
            assert_no_link_components(path.parent)
    except (ValueError, OSError) as error:
        raise TransactionRecoveryError(f"Transaction paths have unsafe parent components: {error}") from error


def _same_recovery_parent(first: Path, second: Path) -> bool:
    """Compare real parents without resolving either leaf entry.

    Args:
        first (Path): Recorded journal entry with a parent to compare.
        second (Path): Expected association entry with a parent to compare.

    Returns:
        bool: Whether both checked lexical parents resolve to the same directory spelling.

    Raises:
        TransactionRecoveryError: A parent contains links or cannot be inspected safely.
        OSError: Resolving a checked parent fails.
    """
    _assert_recovery_parents(first, second)
    return first.parent.resolve(strict=False) == second.parent.resolve(strict=False)


def _same_recovery_entry(first: Path, second: Path) -> bool:
    """Compare safe parents while leaving the leaf entry itself unresolved.

    Args:
        first (Path): Recorded journal path or its parent.
        second (Path): Expected current association path or its parent.

    Returns:
        bool: Whether both names identify the same lexical entry below real resolved parents. This also accepts
            older journals that collapsed harmless parent components without following a leaf symlink.

    Raises:
        TransactionRecoveryError: A parent path contains links or cannot be inspected safely.
        OSError: Resolving a checked parent fails.
    """
    return Path(first.name) == Path(second.name) and _same_recovery_parent(first, second)


def _validate_manifest_restore_entries(data: dict, workspace: Path) -> None:
    """Validate self-contained AD restore records before replaying their swaps.

    Args:
        data (dict): Operation-specific payload, validated before destructive recovery actions.
        workspace (Path): Private transaction workspace containing staged metadata and relative edit names.

    Returns:
        None: No return value; failure handling follows this operation's contract.

    Raises:
        TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
            is retained.
    """

    # Reject malformed payload shape before deriving trusted storage boundaries.
    entries = data.get("entries")
    if not isinstance(entries, list):
        raise TransactionRecoveryError("Manifest restore journal has no entry list.")

    # Resolve transaction storage before comparing external restore destinations.
    workspace = workspace.resolve(strict=False)
    scope_root = workspace.parent.parent.resolve(strict=False)
    transaction_root = workspace.parent.resolve(strict=False)
    seen_ids = set()
    destinations = []

    # Validate each identity and generated path before considering pairwise overlap.
    for entry in entries:
        if not isinstance(entry, dict):
            raise TransactionRecoveryError("Manifest restore journal entry must be an object.")
        folder_id = entry.get("folder_id")
        if not isinstance(folder_id, str) or not folder_id or folder_id in seen_ids:
            raise TransactionRecoveryError("Manifest restore journal has an invalid or duplicate association ID.")
        seen_ids.add(folder_id)
        for key in ("stage", "destination", "backup"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise TransactionRecoveryError(f"Manifest restore journal path '{key}' must be a nonempty string.")
        if type(entry.get("had_original")) is not bool:
            raise TransactionRecoveryError("Manifest restore journal 'had_original' must be a boolean.")
        if "original_name" in entry:
            raise TransactionRecoveryError("Manifest restore journals cannot specify an original merge name.")
        stage = Path(entry["stage"])
        destination = Path(entry["destination"])
        backup = Path(entry["backup"])

        # Standalone restore requires absolute staging, destination and backup siblings.
        if not stage.is_absolute() or not destination.is_absolute() or not backup.is_absolute():
            raise TransactionRecoveryError("Manifest restore journal paths must be absolute.")
        _assert_recovery_parents(stage, destination, backup)
        if stage.parent.resolve(strict=False) != destination.parent.resolve(strict=False):
            raise TransactionRecoveryError("Manifest restore staging path must be beside its destination.")
        if is_link_or_junction(stage) or not stage.name.startswith(f"{destination.name}_staging_"):
            raise TransactionRecoveryError("Manifest restore staging path is not a generated destination sibling.")
        if backup.parent != destination.parent or not backup.name.startswith(f"{destination.name}_bck_"):
            raise TransactionRecoveryError("Manifest restore backup is not a generated sibling of its destination.")

        # Live targets must not overlap the catalogue transaction storage.
        resolved_destination = destination.resolve(strict=False)
        if resolved_destination == scope_root or scope_root in resolved_destination.parents:
            raise TransactionRecoveryError("Manifest restore destination overlaps catalogue transaction storage.")
        if resolved_destination == transaction_root or transaction_root in resolved_destination.parents:
            raise TransactionRecoveryError("Manifest restore destination overlaps its transaction workspace.")
        destinations.append((folder_id, resolved_destination))

    # Compare all resolved destinations only after their individual records are valid.
    for index, (folder_id, destination) in enumerate(destinations):
        for other_id, other_destination in destinations[index + 1 :]:
            if destination == other_destination or destination in other_destination.parents or other_destination in destination.parents:
                raise TransactionRecoveryError(f"Manifest restore destinations '{folder_id}' and '{other_id}' overlap or are nested.")


def _validate_replacement_entries(operation: str, data: dict, storage, workspace: Path) -> None:
    """Constrain journal swaps to the current snapshot and its live associations.

    Args:
        operation (str): Operation discriminator; determines which path and recovery policy applies.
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
    if not isinstance(data.get("entries"), list):
        raise TransactionRecoveryError("Replacement journal has no entry list.")
    local_paths = None
    if operation == "install" and data.get("local_install") is True:
        from pylizlib.core.os.snap.storage.client_state import client_state_root
        from pylizlib.core.os.snap.storage.destinations import validate_backup_separation, validate_destructive_destinations

        records = data.get("installed_destinations")
        if not isinstance(records, list) or any(
            not isinstance(item, dict) or not isinstance(item.get("folder_id"), str) or not isinstance(item.get("path"), str) or not Path(item["path"]).is_absolute() for item in records
        ):
            raise TransactionRecoveryError("Invalid local installation destinations.")
        local_paths = {item["folder_id"]: Path(item["path"]) for item in records}
        if len(local_paths) != len(records):
            raise TransactionRecoveryError("Duplicate local installation destinations.")
        validate_destructive_destinations(
            local_paths.items(),
            catalogue_path=storage.path_catalogue,
            origin_os=None,
            operation="recover installation",
            backup_path=storage.settings.backup_path,
        )
        validate_backup_separation(local_paths.values(), client_state_root(storage.path_catalogue, storage.settings))
    validator = ReplacementValidator(operation, storage, workspace, local_paths=local_paths)
    for entry in data["entries"]:
        validator.validate_entry(entry)
    if operation == "install" and "installed_destinations" in data:
        installed_destinations = data["installed_destinations"]
        if not isinstance(installed_destinations, list):
            raise TransactionRecoveryError("Install journal has an invalid installed destination list.")
        expected = local_paths if local_paths is not None else {association.folder_id: Path(association.original_path).absolute() for association in storage.snapshot.directories}
        seen = set()
        for record in installed_destinations:
            if not isinstance(record, dict) or not isinstance(record.get("folder_id"), str) or not isinstance(record.get("path"), str):
                raise TransactionRecoveryError("Install journal has an invalid installed destination entry.")
            folder_id = record["folder_id"]
            path = Path(record["path"])
            if folder_id not in expected or not path.is_absolute() or path != expected[folder_id] or folder_id in seen:
                raise TransactionRecoveryError("Install journal destination does not match its association.")
            seen.add(folder_id)
        if seen != set(expected):
            raise TransactionRecoveryError("Install journal installed destination list is incomplete.")
    validator.validate_staging_roots(data.get("staging_roots", []))
    _validate_metadata_paths(data, storage, workspace)


def _complete_replacements(journal: SnapshotTransactionJournal, data: dict, *, committed: bool) -> None:
    """Confirm every decided replacement before allowing cleanup.

    Args:
        journal (SnapshotTransactionJournal): Journal determining the replacement identity policy.
        data (dict): Operation-specific payload, validated before destructive recovery actions.
        committed (bool): Whether only post-commit cleanup remains.

    Returns:
        None: When each live copy meets its recovery policy.
    """
    swaps = [
        ReplacementSwap(
            entry,
            tracked=journal.tracks_publication,
            portable=journal.portable_swap,
            content_tracked=journal.tracks_content,
        )
        for entry in data["entries"]
    ]
    for swap in swaps:
        swap.complete(committed=committed)


def _cleanup_replacements(data: dict, *, preserve_originals: bool = False) -> None:
    """Delete staging after commit and optionally retain displaced external originals.

    Args:
        data (dict): Operation-specific payload, validated before destructive recovery actions.
        preserve_originals (bool): Keep displaced user directories at their generated backup paths so late writes
            through handles opened before publication remain recoverable.

    Returns:
        None: No return value; failure handling follows this operation's contract.
    """
    for entry in data.get("entries", []):
        backup = Path(entry["backup"])
        if preserve_originals and entry.get("had_original") is True:
            logger.info("Retained original directory for manual review and deletion path=%s", backup)
        else:
            _remove_path(backup)
        _remove_path(Path(entry["stage"]))
    for path in data.get("staging_roots", []):
        _remove_path(Path(path))


@dataclass(frozen=True)
class ReplacementPaths:
    """Name the three native paths of one validated replacement record.

    Attributes:
        stage (Path): Owned staging copy before publication.
        destination (Path): Final copy target.
        backup (Path): Recoverable original target.
    """

    stage: Path
    destination: Path
    backup: Path


class ReplacementValidator:
    """Apply common record checks, then the current operation's path policy.

    Attributes:
        operation (str): Operation name selecting recovery policy or identifying the operation in diagnostics.
        workspace (Path): Private transaction directory owning staged metadata and relative edit entries.
        associations (dict[str, SnapDirAssociation]): Expected associations in their persisted/archive order.
        root (Path): Root directory for the tree operation; link and existence policy is described above.

    Notes:
        Use one instance for one plan. Resolving paths and reading directory_name retain existing filesystem/model
        validation side effects; this validator does not mutate the journal dictionary.
    """

    def __init__(self, operation: str, storage, workspace: Path, *, local_paths: dict[str, Path] | None = None):
        """Capture the current association map and resolved stored-snapshot root.

        Args:
            operation (str): Operation name selecting recovery policy or identifying the operation in diagnostics.
            storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
                for this operation.
            workspace (Path): Private transaction directory owning staged metadata and relative edit entries.
            local_paths (dict[str, Path] | None): Current client's live destinations keyed by folder ID; None uses
                the saved origin paths.

        Returns:
            None: No return value.
        """
        self.operation = operation
        self.workspace = workspace
        self.associations = {association.folder_id: association for association in storage.snapshot.directories}
        self.root = storage.path_snapshot.resolve(strict=False)
        self.live_paths = local_paths if local_paths is not None else {folder_id: Path(association.original_path).absolute() for folder_id, association in self.associations.items()}

    def validate_entry(self, entry: dict) -> None:
        """Validate identity and field shape before dispatching operation path checks.

        Args:
            entry (dict): One persisted replacement record whose fields are checked before path replay.

        Returns:
            None: No return value.

        Raises:
            TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
                is retained.
        """
        if not isinstance(entry, dict) or not isinstance(entry.get("folder_id"), str):
            raise TransactionRecoveryError("Replacement journal entry has no association identity.")
        association = self.associations.get(entry["folder_id"])

        # A commit-decided edit does not use this handler; other replacement
        # operations must still match the persisted association set.
        if association is None and (self.operation != "install" or entry["folder_id"] not in self.live_paths):
            raise TransactionRecoveryError(f"Unknown association in transaction: {entry['folder_id']!r}.")
        for key in ("stage", "destination", "backup"):
            if not isinstance(entry.get(key), str) or not entry[key]:
                raise TransactionRecoveryError(f"Replacement journal path '{key}' must be a nonempty string.")
        if type(entry.get("had_original")) is not bool:
            raise TransactionRecoveryError("Replacement journal 'had_original' must be a boolean.")
        if entry.get("merge_child", False) and self.operation != "install":
            raise TransactionRecoveryError("Only install journals may contain merge entries.")
        if "stage_root" in entry and not isinstance(entry["stage_root"], str):
            raise TransactionRecoveryError("Replacement journal stage root must be a string.")
        stage = Path(entry["stage"])
        destination = Path(entry["destination"])
        backup = Path(entry["backup"])
        if "original_name" in entry:
            if self.operation != "install" or entry.get("merge_child") is not True or not entry["had_original"]:
                raise TransactionRecoveryError("Only colliding install merge entries can specify an original name.")
            try:
                original_name = validate_directory_component(entry["original_name"], "install merge original name")
            except (TypeError, ValueError) as error:
                raise TransactionRecoveryError(str(error)) from error
            if original_name == destination.name or original_name.casefold() != destination.name.casefold():
                raise TransactionRecoveryError("Install merge original name does not match its destination.")
        paths = ReplacementPaths(stage, destination, backup)
        if self.operation in {"install", "restore_associations"}:
            self._validate_external_paths(entry, paths)
        elif self.operation == "sync":
            self._validate_sync_paths(association, paths)
        for path in (stage, destination, backup):
            if path.name in {"", ".", ".."}:
                raise TransactionRecoveryError("Transaction journal contains an invalid path.")

    def _validate_external_paths(self, entry: dict, paths: ReplacementPaths) -> None:
        """Constrain install/restore targets and their distinct staging ownership.

        Args:
            entry (dict): One persisted replacement record whose fields are checked before path replay.
            association (SnapDirAssociation): Directory association providing stable folder_id, original source and
                stored directory name.
            paths (ReplacementPaths): Ordered filesystem entries to inspect or clean up under the calling policy.

        Returns:
            None: No return value.

        Raises:
            TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
                is retained.
        """
        stage, destination, backup = paths.stage, paths.destination, paths.backup
        live = self.live_paths[entry["folder_id"]]
        _assert_recovery_parents(live, stage, destination, backup)
        if self.operation == "install" and entry.get("merge_child"):
            if not _same_recovery_entry(destination.parent, live) or stage.parent != Path(entry.get("stage_root", stage.parent)):
                raise TransactionRecoveryError("Install merge journal escaped its associated directory.")
        elif not _same_recovery_entry(destination, live):
            raise TransactionRecoveryError("Transaction destination does not match its association.")
        if backup.parent != destination.parent or not backup.name.startswith(f"{destination.name}_bck_"):
            raise TransactionRecoveryError("External backup path is not a generated sibling of its destination.")
        stage_root = Path(entry.get("stage_root", stage.parent))
        if self.operation == "restore_associations":
            if not stage.resolve(strict=False).is_relative_to(self.workspace.resolve(strict=False)):
                raise TransactionRecoveryError("Restore staging path escaped its transaction workspace.")
        else:
            live_root = destination.parent if entry.get("merge_child") else destination
            if stage_root.parent != live_root.parent or not stage_root.name.startswith(f"{live.name}_staging_"):
                raise TransactionRecoveryError("Install staging path is not a generated sibling of its destination.")
            if not entry.get("merge_child") and stage != stage_root:
                raise TransactionRecoveryError("Install staging directory does not match its journal entry.")

    def _validate_sync_paths(self, association, paths: ReplacementPaths) -> None:
        """Require generated sync siblings directly below the stored snapshot root.

        Args:
            association (SnapDirAssociation): Directory association providing stable folder_id, original source and
                stored directory name.
            paths (ReplacementPaths): Ordered filesystem entries to inspect or clean up under the calling policy.

        Returns:
            None: No return value.

        Raises:
            TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
                is retained.
        """
        stage, destination, backup = paths.stage, paths.destination, paths.backup
        expected = self.root / association.directory_name
        if destination != expected or stage.parent != self.root or backup.parent != self.root:
            raise TransactionRecoveryError("Sync transaction paths must be direct children of the snapshot root.")
        if not stage.name.startswith(f"{expected.name}_staging_") or not backup.name.startswith(f"{expected.name}_bck_"):
            raise TransactionRecoveryError("Sync transaction uses an unexpected staging or backup name.")

    def validate_staging_roots(self, staging_roots: object) -> None:
        """Check all shared staging roots after individual replacement entries.

        Args:
            staging_roots (object): Generated staging-root paths owned by this operation and eligible for journal
                cleanup.

        Returns:
            None: No return value.

        Raises:
            TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
                is retained.
        """
        if not isinstance(staging_roots, list):
            raise TransactionRecoveryError("Replacement journal staging roots must be a list.")
        for raw_path in staging_roots:
            if not isinstance(raw_path, str) or not raw_path:
                raise TransactionRecoveryError("Replacement journal staging root must be a nonempty string.")
            path = Path(raw_path)
            _assert_recovery_parents(path)
            if self.operation == "sync":
                allowed = path.parent == self.root and any(path.name.startswith(f"{association.directory_name}_staging_") for association in self.associations.values())
            elif self.operation == "install":
                allowed = any(_same_recovery_parent(path, live) and path.name.startswith(f"{live.name}_staging_") for live in self.live_paths.values())
            else:
                allowed = False
            if not allowed:
                raise TransactionRecoveryError("Replacement journal staging root is outside its generated staging paths.")


def recover_manifest_restore(
    journal: SnapshotTransactionJournal,
    state: str,
    data: dict,
    *,
    retained_registry: RetainedOriginalRegistry | None = None,
) -> None:
    """Recover a standalone AD restore without requiring catalogue snapshot metadata.

    Args:
        journal (SnapshotTransactionJournal): Transaction journal owning staged paths, persisted decisions and
            cleanup.
        state (str): Known journal decision; validation of names does not impose a new transition graph.
        data (dict): Decoded JSON value or metadata mapping; fields are validated without implicit schema
            coercion.
        retained_registry (RetainedOriginalRegistry | None): Override for the registry that owns displaced entries.

    Returns:
        None: No return value.

    Raises:
        TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
            is retained.
    """
    _validate_manifest_restore_entries(data, journal.workspace)
    if state in {"prepared", "rollback_decided"}:
        retained_registry = retained_registry or RetainedOriginalRegistry(journal.scope_root)
        rollback_replacements(journal, data["entries"], retained_registry=retained_registry)
        journal.cleanup()
        return
    if state in {"commit_decided", "committed"}:
        _complete_replacements(journal, data, committed=state == "committed")
        if state == "commit_decided":
            journal.set_state("committed")
        snapshot_id = data.get("snapshot_id")
        if snapshot_id is not None:
            if not isinstance(snapshot_id, str) or not snapshot_id:
                raise TransactionRecoveryError("Manifest restore journal has an invalid snapshot ID.")
            retained_registry = retained_registry or RetainedOriginalRegistry(journal.scope_root)
            retained_registry.register_transaction(
                snapshot_id,
                journal.workspace.name,
                "restore_associations_manifest",
                data["entries"],
            )
        _cleanup_replacements(data, preserve_originals=True)
        journal.cleanup()
        return
    raise TransactionRecoveryError("Manifest restore journal has an unsupported state.")


def recover_replacements(journal: SnapshotTransactionJournal, state: str, data: dict, storage, operation: str) -> None:
    """Recover install/sync/legacy AD replacements with the matching metadata policy.

    Args:
        journal (SnapshotTransactionJournal): Transaction journal owning staged paths, persisted decisions and
            cleanup.
        state (str): Known journal decision; validation of names does not impose a new transition graph.
        data (dict): Decoded JSON value or metadata mapping; fields are validated without implicit schema
            coercion.
        storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
            for this operation.
        operation (str): Operation name selecting recovery policy or identifying the operation in diagnostics.

    Returns:
        None: No return value.
    """
    _validate_replacement_entries(operation, data, storage, journal.workspace)
    if state in {"prepared", "rollback_decided"}:
        registry = RetainedOriginalRegistry.for_catalogue(storage.path_catalogue, storage.settings)
        rollback_replacements(journal, data["entries"], retained_registry=registry)
        for path in data.get("staging_roots", []):
            _remove_path(Path(path))
        if state == "rollback_decided" and data.get("metadata"):
            _restore_old_metadata(journal, data, storage)
        journal.cleanup()
        return
    if state in {"commit_decided", "committed"}:
        _complete_replacements(journal, data, committed=state == "committed")
        if operation in {"install", "restore_associations"}:
            RetainedOriginalRegistry.for_catalogue(storage.path_catalogue, storage.settings).register_transaction(
                storage.snapshot.id,
                data.get("installation_id") or journal.workspace.name,
                operation,
                data.get("entries", []),
            )
        if state == "commit_decided":
            if operation == "install" and data.get("local_install") is True:
                complete_local_install(storage, data, operation_id=data.get("installation_id") or journal.workspace.name)
            else:
                _publish_new_metadata(journal, data, storage)
            if operation == "install" and not data.get("local_install") and "installed_destinations" in data:
                records = [InstalledCopy(item["folder_id"], Path(item["path"])) for item in data["installed_destinations"]]
                InstalledCopyRegistry.for_catalogue(storage.path_catalogue, storage.settings).register(storage.snapshot.id, records, installation_id=data.get("installation_id", ""))
            journal.set_state("committed")
        _cleanup_replacements(data, preserve_originals=operation in {"install", "restore_associations"})
        journal.cleanup()
