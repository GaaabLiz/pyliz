"""Change one stored association through the manager's legacy API."""

from datetime import datetime
from pathlib import Path
from typing import Literal

from pylizlib.core.data.gen import gen_random_string
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.directories import remove_directory_or_move_to_temp
from pylizlib.core.os.filesystem.tree import exclude_source_directories
from pylizlib.core.os.snap.domain import SnapDirAssociation
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.transactions import recover_storage_transactions


def add_directory(storage: SnapshotStorage, source: Path) -> None:
    """Capture one new association, then append it to the model and save JSON.

    The caller holds the catalogue lock throughout the operation.

    Args:
        storage (SnapshotStorage): Live snapshot and its captured storage paths.
        source (Path): Directory to capture.

    Returns:
        None: The association and its metadata have been saved.

    Raises:
        ValueError: The source is missing or is not a directory.
    """
    logger.info("Adding snapshot association snapshot=%s source=%s", storage.snapshot.id, source)
    recover_storage_transactions(storage)
    if not source.exists() or not source.is_dir():
        raise ValueError(f"The provided path {source} is not a valid directory.")

    snapshot = storage.snapshot
    used_ids = {association.folder_id for association in snapshot.directories}
    index = max((association.index for association in snapshot.directories), default=0) + 1
    root = storage.root_path()
    while True:
        folder_id = gen_random_string(storage.settings.folder_id_length)
        if folder_id in used_ids:
            continue
        association = SnapDirAssociation(index=index, original_path=source.as_posix(), folder_id=folder_id)
        stored_path = root / association.directory_name
        if not stored_path.exists() and not stored_path.is_symlink():
            break
        used_ids.add(folder_id)

    with exclude_source_directories((Path(association.original_path),), storage.settings.local_source_excluded_directory_prefixes):
        association.copy_install_to(root, copy_strategy=storage.settings.copy_strategy, manifest={})

    snapshot.directories.append(association)
    storage.save_json()
    logger.info("Added snapshot association snapshot=%s folder_id=%s stored_path=%s", snapshot.id, association.folder_id, stored_path)


def remove_directory(storage: SnapshotStorage, folder_id: str) -> None:
    """Remove one stored copy, then update the model and save JSON.

    The caller holds the catalogue lock throughout the operation.

    Args:
        storage (SnapshotStorage): Live snapshot and its captured storage paths.
        folder_id (str): Stable ID of the associated directory to remove.

    Returns:
        None: The matching association was removed, or the ID was absent.
    """
    logger.info("Removing snapshot association snapshot=%s folder_id=%s", storage.snapshot.id, folder_id)
    recover_storage_transactions(storage)
    snapshot = storage.snapshot
    association = next((item for item in snapshot.directories if item.folder_id == folder_id), None)
    if association:
        remove_directory_or_move_to_temp(storage.child_path(association.directory_name))
        snapshot.directories.remove(association)
        storage.save_json()
        logger.info("Removed snapshot association snapshot=%s folder_id=%s", snapshot.id, folder_id)
    else:
        logger.debug("Snapshot association not found snapshot=%s folder_id=%s", snapshot.id, folder_id)


def update_metadata_fields(
    storage: SnapshotStorage,
    field_names: tuple[str, ...],
    *,
    timestamp_field: Literal["date_modified", "date_last_modified"],
) -> None:
    """Apply separate, ordered writes under the caller's catalogue lock.

    A failure can leave earlier fields published. The live timestamp is
    assigned only after the timestamp write succeeds.

    Args:
        storage (SnapshotStorage): Live model, validated paths and metadata adapter.
        field_names (tuple[str, ...]): Snapshot attributes to write in order.
        timestamp_field (str): Timestamp to write last and then set on the live model.

    Returns:
        None: The selected fields and timestamp were saved.
    """
    logger.info("Updating snapshot metadata snapshot=%s fields=%s timestamp_field=%s", storage.snapshot.id, field_names, timestamp_field)
    recover_storage_transactions(storage)
    snapshot = storage.snapshot
    snapshot.validate()
    path = storage.child_path(storage.settings.json_filename)
    for name in field_names:
        storage.metadata.update_field(path, name, getattr(snapshot, name))
    storage.metadata.update_field(path, timestamp_field, datetime.now().isoformat())
    setattr(snapshot, timestamp_field, datetime.now())
    logger.info("Updated snapshot metadata snapshot=%s fields=%s", snapshot.id, (*field_names, timestamp_field))
