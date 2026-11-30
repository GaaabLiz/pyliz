"""Validate extracted snapshot metadata and prepare staged imports."""

import json
from pathlib import Path

from pylizlib.core.os.snap.domain import BackupType, Snapshot, SnapshotSettings
from pylizlib.core.os.snap.integrity import build_integrity_manifest
from pylizlib.core.os.snap.operations.backup.associations import association_identities
from pylizlib.core.os.snap.operations.backup_manifest import BACKUP_MANIFEST_NAME, parse_backup_manifest
from pylizlib.core.os.snap.operations.destinations import validate_associations_outside_backups
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.paths import assert_no_operational_storage
from pylizlib.core.os.snap.storage.publication import validate_staged_snapshot_tree


def prepare_staged_import(staged_path: Path, snapshot_id: str, settings: SnapshotSettings) -> None:
    """Validate a private staged import and upgrade its legacy metadata when enabled.

    Args:
        staged_path (Path): Complete private copy, before it is published.
        snapshot_id (str): Snapshot ID expected in the staged metadata.
        settings (SnapshotSettings): Metadata filename, backup directory and legacy migration preference.

    Returns:
        None: Existing manifests were checked and any legacy migration completed.

    Notes:
        Newly recorded hashes describe the imported bytes. Legacy storage names
        and association IDs remain stable. Original source paths are never scanned.
    """
    json_filename = settings.json_filename
    snapshot = validate_staged_snapshot_tree(staged_path, snapshot_id, json_filename)
    validate_associations_outside_backups(snapshot, settings.backup_path)
    if not settings.allow_unverified_legacy_snapshots:
        return

    json_path = staged_path / json_filename
    raw = json.loads(SnapshotSerializer.read_text(json_path))
    migrated = "capture_started_at" not in raw or "capture_completed_at" not in raw
    migrated |= any("storage_name" not in association for association in raw.get("directories", []))
    for association in snapshot.directories:
        if association.integrity_manifest is None:
            association.record_captured_content(build_integrity_manifest(staged_path / association.directory_name))
            migrated = True
    if migrated:
        SnapshotSerializer.to_json(snapshot, json_path)


def read_imported_snapshot(temp_dir_path: Path, settings: SnapshotSettings) -> Snapshot:
    """Read extracted metadata and validate its optional SD export manifest.

    Args:
        temp_dir_path (Path): Extraction root owned by import_snapshot.
        settings (SnapshotSettings): Settings selecting the snapshot JSON filename.

    Returns:
        Snapshot: Parsed domain model after identity/association checks. A valid export manifest is removed so it
            does not enter stored snapshot content.

    Raises:
        ValueError: If operational transaction storage is present, JSON is missing/invalid or the optional export
            manifest disagrees with its type, ID or association set.
        OSError: If reading or removing a manifest fails outside the mapped errors.
    """
    assert_no_operational_storage(temp_dir_path)
    json_path = temp_dir_path / settings.json_filename
    if not json_path.is_file():
        raise ValueError(f"The zip file does not contain a snapshot json file ('{settings.json_filename}').")

    try:
        snapshot_to_import = SnapshotSerializer.from_json(json_path)
    except Exception as e:
        raise ValueError(f"Failed to read snapshot data from json: {e}")

    backup_manifest_path = temp_dir_path / BACKUP_MANIFEST_NAME
    if backup_manifest_path.is_file():
        try:
            backup_manifest = parse_backup_manifest(json.loads(backup_manifest_path.read_text(encoding="utf-8")))
        except Exception as error:
            raise ValueError(f"Snapshot export contains an invalid backup manifest: {error}") from error
        if backup_manifest.backup_type != BackupType.SNAPSHOT_DIRECTORY or backup_manifest.snapshot_id != snapshot_to_import.id:
            raise ValueError("Snapshot export manifest does not match its snapshot JSON.")
        manifest_associations = association_identities(backup_manifest.associations)
        snapshot_associations = association_identities(snapshot_to_import.directories)
        if manifest_associations != snapshot_associations:
            raise ValueError("Snapshot export associations do not match its snapshot JSON.")
        backup_manifest_path.unlink()
    return snapshot_to_import
