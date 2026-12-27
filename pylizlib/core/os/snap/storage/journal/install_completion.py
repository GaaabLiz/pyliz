"""Publish a committed installation's narrow, idempotent shared update."""

import hashlib
import json
from datetime import datetime
from pathlib import Path

from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.install_registry import InstalledCopy, InstalledCopyRegistry
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry


def installation_revision(storage: SnapshotStorage) -> str:
    """Identify the captured generation independently of editable descriptions and installation dates.

    Args:
        storage (SnapshotStorage): Snapshot metadata whose captured generation is fingerprinted.

    Returns:
        str: SHA-256 digest of the snapshot identity, capture timestamps, and folder associations.
    """
    metadata = json.loads(storage.metadata.read_bytes(storage.path_snapshot_json))
    generation = {key: metadata.get(key) for key in ("id", "date_created", "capture_started_at", "capture_completed_at")}
    generation["directories"] = metadata.get("directories", [])
    return hashlib.sha256(json.dumps(generation, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def complete_local_install(storage: SnapshotStorage, data: dict, *, operation_id: str | None = None) -> None:
    """Record the local installation and update only the shared last-used field.

    Args:
        storage (SnapshotStorage): Snapshot metadata and settings for the completed local installation.
        data (dict): Journal payload containing installed destinations, metadata revision, and last-used time.
        operation_id (str | None): Transaction workspace identity used when an older journal lacks an installation ID.

    Returns:
        None: Local installation records are written and matching shared metadata is updated.
    """
    records = [InstalledCopy(item["folder_id"], Path(item["path"])) for item in data["installed_destinations"]]
    InstalledCopyRegistry.for_catalogue(storage.path_catalogue, storage.settings).register(storage.snapshot.id, records, installation_id=data.get("installation_id", ""))
    RetainedOriginalRegistry.for_catalogue(storage.path_catalogue, storage.settings).register_transaction(
        storage.snapshot.id,
        operation_id or data.get("installation_id") or f"legacy-{storage.snapshot.id}-{data.get('last_used', '')}",
        "install",
        data.get("entries", []),
    )
    if installation_revision(storage) != data["revision"]:
        return
    proposed = datetime.fromisoformat(data["last_used"])
    current = storage.metadata.from_json(storage.path_snapshot_json).date_last_used
    if current is None or proposed.timestamp() > current.timestamp():
        storage.metadata.update_field(storage.path_snapshot_json, "date_last_used", proposed.isoformat())
        current = proposed
    storage.snapshot.date_last_used = current
