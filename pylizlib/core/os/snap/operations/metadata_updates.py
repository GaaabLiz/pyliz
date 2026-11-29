"""Persist ordered field updates for the manager's legacy metadata methods."""

from datetime import datetime
from typing import Literal

from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.transactions import recover_storage_transactions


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
    recover_storage_transactions(storage)
    snapshot = storage.snapshot
    snapshot.validate()
    path = storage.child_path(storage.settings.json_filename)
    for name in field_names:
        storage.metadata.update_field(path, name, getattr(snapshot, name))
    storage.metadata.update_field(path, timestamp_field, datetime.now().isoformat())
    setattr(snapshot, timestamp_field, datetime.now())
