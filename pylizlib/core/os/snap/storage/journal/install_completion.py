"""Publish a committed installation's narrow, idempotent shared update."""

import hashlib
import json
from datetime import datetime
from pathlib import Path

from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.install_registry import InstalledCopy, InstalledCopyRegistry


def installation_revision(storage: SnapshotStorage) -> str:
    """Hash persisted metadata independently of the catalogue-wide installation date."""
    metadata = json.loads(storage.metadata.read_bytes(storage.path_snapshot_json))
    metadata.pop("date_last_used", None)
    return hashlib.sha256(json.dumps(metadata, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def complete_local_install(storage: SnapshotStorage, data: dict) -> None:
    """Record the local installation and update only the shared last-used field."""
    records = [InstalledCopy(item["folder_id"], Path(item["path"])) for item in data["installed_destinations"]]
    InstalledCopyRegistry.for_catalogue(storage.path_catalogue, storage.settings).register(storage.snapshot.id, records)
    if installation_revision(storage) != data["revision"]:
        return
    proposed = datetime.fromisoformat(data["last_used"])
    current = storage.metadata.from_json(storage.path_snapshot_json).date_last_used
    if current is None or proposed.timestamp() > current.timestamp():
        storage.metadata.update_field(storage.path_snapshot_json, "date_last_used", proposed.isoformat())
        current = proposed
    storage.snapshot.date_last_used = current
