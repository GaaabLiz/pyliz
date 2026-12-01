"""Filesystem catalogue scanning with the original tolerant/strict error policy."""

import stat
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import Snapshot, SnapshotSettings
from pylizlib.core.os.snap.storage.metadata import get_snapshot_from_path
from pylizlib.core.os.snap.storage.paths import get_snapshot_json_path, get_snapshot_path, is_operational_storage_name, validate_snapshot_root
from pylizlib.core.os.snap.storage.transactions import TRANSACTION_DIRECTORY as TRANSACTION_DIRECTORY


def _is_operational_directory(name: str) -> bool:
    """Identify catalogue-root transaction, staging and backup containers.

    Args:
        name (str): Attribute or filesystem-entry name inspected by this operation.

    Returns:
        bool: Whether a name belongs to transaction, staging or backup storage excluded from catalogue entries.
    """
    return is_operational_storage_name(name) or name.startswith("_staging_") or "_staging_" in name or "_bck_" in name


def read_snapshot_by_id(path_catalogue: Path, snap_id: str, settings: SnapshotSettings) -> Snapshot | None:
    """Load one published snapshot directly, without scanning the catalogue.

    Args:
        path_catalogue (Path): Catalogue root retained by this collaborator.
        snap_id (str): Snapshot ID identifying the catalogue entry, rather than its display name.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.

    Returns:
        Snapshot | None: Matching metadata model or None for an invalid ID, missing tree, parse/I/O failure or ID
            mismatch.
    """
    if not isinstance(snap_id, str) or not snap_id or _is_operational_directory(snap_id):
        return None
    try:
        snapshot_path = get_snapshot_path(snap_id, path_catalogue)
        if not snapshot_path.is_dir():
            return None
        snapshot = get_snapshot_from_path(snapshot_path, settings.json_filename)
        if snapshot is None or snapshot.id != snap_id:
            logger.error(f"Skipping snapshot directory '{snapshot_path}': metadata ID does not match the requested ID '{snap_id}'.")
            return None
        return snapshot
    except Exception:
        logger.exception("Failed to load snapshot id=%s catalogue=%s", snap_id, path_catalogue)
        return None


def read_catalogue(
    path_catalogue: Path, settings: SnapshotSettings, *, strict: bool = False, require_complete: bool = False, unreadable_snapshots: list[tuple[Path, str]] | None = None
) -> list[Snapshot]:
    """Retrieves all snapshots from the catalogue.

    Args:
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
        strict (bool): Propagate filesystem errors instead of skipping unreadable entries.
        require_complete (bool): Require every candidate snapshot directory to have readable, matching metadata.
        unreadable_snapshots (list[tuple[Path, str]] | None): Optional collector for skipped paths and reasons.

    Returns:
        list[Snapshot]: A list of Snapshot objects found in the catalogue.
    """
    path_catalogue.mkdir(parents=True, exist_ok=True)
    snapshots: list[Snapshot] = []
    for current_dir in path_catalogue.iterdir():
        if _is_operational_directory(current_dir.name):
            continue
        try:
            mode = current_dir.stat().st_mode
            if not stat.S_ISDIR(mode):
                continue
            snap = get_snapshot_from_path(current_dir, settings.json_filename)
            if snap is None or current_dir.name != snap.id:
                raise ValueError("Missing snapshot metadata or ID does not match its directory.")
            snapshots.append(snap)
        except Exception as error:
            if (strict or require_complete) and isinstance(error, OSError):
                raise
            if require_complete:
                raise ValueError(f"Cannot read snapshot '{current_dir.name}' for complete catalogue export: {error}") from error
            if unreadable_snapshots is not None:
                unreadable_snapshots.append((current_dir, str(error).strip() or type(error).__name__))
            logger.warning(f"Skipping unreadable snapshot entry '{current_dir}': {error}")
    return snapshots


def find_snapshot_directory(path_catalogue: Path, snapshot: Snapshot, settings: SnapshotSettings) -> Path | None:
    """Locate an already loaded snapshot by checking its stored directory and metadata file.

    Args:
        path_catalogue (Path): Root of the catalogue containing the snapshot.
        snapshot (Snapshot): Loaded snapshot whose ID selects its directory.
        settings (SnapshotSettings): Settings that select the metadata filename.

    Returns:
        Path | None: Contained snapshot directory if the directory and metadata file exist, otherwise None.
    """
    if _is_operational_directory(snapshot.id):
        return None
    try:
        snapshot_path = validate_snapshot_root(snapshot.folder_name, path_catalogue)
        metadata_path = get_snapshot_json_path(snapshot.folder_name, path_catalogue, settings.json_filename)
    except ValueError:
        return None
    if not snapshot_path.is_dir() or not metadata_path.is_file():
        return None
    return snapshot_path
