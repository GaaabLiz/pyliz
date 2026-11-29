"""Change one stored association through the manager's legacy API."""

from pathlib import Path

from pylizlib.core.data.gen import gen_random_string
from pylizlib.core.os.filesystem.directories import remove_directory_or_move_to_temp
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

    association.copy_install_to(root, copy_strategy=storage.settings.copy_strategy, manifest={})
    snapshot.directories.append(association)
    storage.save_json()


def remove_directory(storage: SnapshotStorage, folder_id: str) -> None:
    """Remove one stored copy, then update the model and save JSON.

    The caller holds the catalogue lock throughout the operation.

    Args:
        storage (SnapshotStorage): Live snapshot and its captured storage paths.
        folder_id (str): Stable ID of the associated directory to remove.

    Returns:
        None: The matching association was removed, or the ID was absent.
    """
    recover_storage_transactions(storage)
    snapshot = storage.snapshot
    association = next((item for item in snapshot.directories if item.folder_id == folder_id), None)
    if association:
        remove_directory_or_move_to_temp(storage.child_path(association.directory_name))
        snapshot.directories.remove(association)
        storage.save_json()
