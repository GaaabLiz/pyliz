"""Validate and recover the temporary moves made by associated-folder removal."""

import stat
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.durability import rename_and_sync
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.storage.client_state import client_state_root, local_transaction_scope
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.destinations import validate_backup_separation, validate_destructive_destinations
from pylizlib.core.os.snap.storage.journal.record import SnapshotTransactionJournal, TransactionRecoveryError


def removal_displacement(journal: SnapshotTransactionJournal, destination: Path, index: int) -> Path:
    """Derive a short same-volume holding path owned by this journal.

    Args:
        journal (SnapshotTransactionJournal): Removal journal with a unique workspace name.
        destination (Path): Confirmed local directory to move.
        index (int): Entry index, unique even for siblings.

    Returns:
        Path: Generated sibling used to retain the original directory before commit.
    """
    retain = journal.payload["payload"].get("retain_displaced", False)
    prefix = ".pyliz-removal-recovery-" if retain else ".pyliz_removing_"
    return destination.with_name(f"{prefix}{journal.workspace.name}_{index}")


def recover_association_removal(journal: SnapshotTransactionJournal, storage: SnapshotStorage) -> None:
    """Restore all displaced folders before commit, or finish cleaning them up after commit.

    Args:
        journal (SnapshotTransactionJournal): Persistent removal intent and commit decision.
        storage (SnapshotStorage): Snapshot state authorizing the recorded local paths.

    Returns:
        None: The journal is resolved, or remains for retry if cleanup fails.

    Raises:
        TransactionRecoveryError: A journal entry is invalid or a destination would be overwritten.
    """
    local = journal.payload["payload"].get("local_removal") is True
    scope = local_transaction_scope(storage.path_catalogue, storage.settings, storage.snapshot.id) if local else storage.path_snapshot.resolve()
    if journal.workspace.parent.parent != scope:
        raise TransactionRecoveryError("Removal journal is outside its snapshot scope.")
    associations = {item.folder_id: Path(item.original_path).absolute() for item in storage.snapshot.directories}
    retain = journal.payload["payload"].get("retain_displaced", False)
    if type(retain) is not bool:
        raise TransactionRecoveryError("Removal journal has an invalid recovery retention flag.")
    entries = journal.payload["payload"].get("entries")
    if not isinstance(entries, list) or not entries:
        raise TransactionRecoveryError("Removal journal is missing its directory entries.")

    targets = []
    for entry in entries:
        folder_id = entry.get("folder_id") if isinstance(entry, dict) else None
        if local:
            raw_path = entry.get("destination") if isinstance(entry, dict) else None
            if not isinstance(folder_id, str) or not isinstance(raw_path, str) or not Path(raw_path).is_absolute():
                raise TransactionRecoveryError("Invalid local removal journal destination.")
            targets.append((folder_id, Path(raw_path)))
        else:
            if not isinstance(folder_id, str) or folder_id not in associations or str(associations[folder_id]) != entry.get("destination"):
                raise TransactionRecoveryError("Removal journal does not match the snapshot associations.")
            targets.append((folder_id, associations[folder_id]))

    if local:
        validate_backup_separation((path for _, path in targets), client_state_root(storage.path_catalogue, storage.settings))

    destinations = validate_destructive_destinations(
        targets,
        catalogue_path=storage.path_catalogue,
        origin_os=None if local else storage.snapshot.os_created,
        backup_path=storage.settings.backup_path,
        operation="recover associated folder removal",
    )
    displaced = []
    for index, path in enumerate(destinations):
        holding_path = removal_displacement(journal, path, index)
        assert_no_link_components(holding_path)
        try:
            mode = holding_path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise TransactionRecoveryError(f"Removal holding path '{holding_path}' is not a directory.")
        displaced.append((path, holding_path))

    if journal.payload["state"] in {"commit_decided", "committed"}:
        if journal.payload["state"] == "commit_decided":
            journal.set_state("committed")
        if retain:
            for path, holding_path in displaced:
                logger.warning("Retained removed directory '%s' for recovery at '%s'.", path, holding_path)
        cleanup_paths = () if retain else tuple(holding_path for _, holding_path in displaced)
        journal.finalize(cleanup_paths, "Associated folder removal")
        return

    for path, holding_path in reversed(displaced):
        if path.exists(follow_symlinks=False):
            raise TransactionRecoveryError(f"Cannot restore '{path}' because it already exists. Its original contents are at '{holding_path}'.")
        rename_and_sync(holding_path, path)
    journal.cleanup()
