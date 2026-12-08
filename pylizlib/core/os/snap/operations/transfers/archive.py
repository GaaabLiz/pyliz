"""Verify exported catalogue ZIPs and prepare extracted snapshot imports."""

import json
import zipfile
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import BackupType, Snapshot, SnapshotSettings
from pylizlib.core.os.snap.integrity import build_integrity_manifest
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_detail, report_phase, with_operation_feedback
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.archives import validate_zip_archive, write_verified_zip
from pylizlib.core.os.snap.storage.archives.contents import validate_archived_associations
from pylizlib.core.os.snap.storage.archives.manifest import BACKUP_MANIFEST_NAME, association_identities, parse_backup_manifest
from pylizlib.core.os.snap.storage.destinations import validate_associations_outside_backups
from pylizlib.core.os.snap.storage.metadata import SnapshotJsonCodec
from pylizlib.core.os.snap.storage.paths import CLIENT_PATHS_DIRECTORY, assert_no_operational_storage, get_snapshot_path, is_operational_storage_name
from pylizlib.core.os.snap.storage.publication import validate_staged_snapshot_tree
from pylizlib.core.os.snap.storage.tree import iter_tree_entries_strict


def export_catalogue_zip(
    path_catalogue: Path,
    settings: SnapshotSettings,
    read_snapshots: Callable[[], list[Snapshot]],
    destination_path: Path,
    file_name: str,
) -> Path | None:
    """Verify a catalogue export before publishing it under catalogue access.

    Args:
        path_catalogue (Path): Directory containing the stored snapshot trees.
        settings (SnapshotSettings): Current archive limits and metadata filename.
        read_snapshots (Callable[[], list[Snapshot]]): Strict lookup for every candidate snapshot.
        destination_path (Path): Directory receiving the ZIP.
        file_name (str): Requested export filename.

    Returns:
        Path | None: Published archive path, or None when there are no snapshots.
    """
    logger.info("Preparing snapshot catalogue export source=%s destination=%s filename=%s", path_catalogue, destination_path, file_name)
    destination_path.mkdir(parents=True, exist_ok=True)
    zip_path = destination_path.joinpath(file_name)
    snapshots = read_snapshots()
    if not snapshots:
        logger.warning("Catalogue is empty. Nothing to export.")
        return None

    validate = partial(_validate_catalogue_export, settings=settings, snapshot_ids={snapshot.id for snapshot in snapshots})
    report_phase(SnapshotOperationPhase.BACKING_UP)
    try:
        result = write_verified_zip(zip_path, _export_members(path_catalogue, snapshots), with_operation_feedback(None, report_detail), validate=validate)
    except Exception:
        logger.exception("Snapshot catalogue export failed archive=%s snapshots=%s", zip_path, len(snapshots))
        raise
    logger.info("Published verified snapshot catalogue export archive=%s snapshots=%s", result, len(snapshots))
    return result


def _export_members(path_catalogue: Path, snapshots: list[Snapshot]) -> Iterator[tuple[Path, Path]]:
    """Enumerate each stored tree after strict catalogue metadata lookup.

    Args:
        path_catalogue (Path): Root containing the snapshot directories.
        snapshots (list[Snapshot]): Snapshot models returned by the catalogue lookup.

    Yields:
        tuple[Path, Path]: Source entry and catalogue-relative archive name, including empty directories.
    """
    for snapshot in snapshots:
        snapshot_dir = get_snapshot_path(snapshot.id, path_catalogue)
        for tree_entry in iter_tree_entries_strict(snapshot_dir):
            relative = tree_entry.relative_to(snapshot_dir)
            if relative.parts[0] != CLIENT_PATHS_DIRECTORY:
                yield tree_entry, Path(snapshot.id) / relative


def _validate_catalogue_export(archive_path: Path, *, settings: SnapshotSettings, snapshot_ids: set[str]) -> None:
    """Verify each staged snapshot using its archived metadata and contents.

    Args:
        archive_path (Path): Closed temporary archive before replacing an existing export.
        settings (SnapshotSettings): Current archive limits and metadata filename.
        snapshot_ids (set[str]): Expected top-level snapshot IDs.

    Returns:
        None: When all exported snapshots meet import preflight and available manifests.

    Raises:
        ValueError: Missing or unexpected snapshots, invalid layout or invalid archived metadata.
        SnapshotIntegrityError: A stored manifest does not match archived contents.
    """
    report_phase(SnapshotOperationPhase.VERIFYING)
    validate_zip_archive(
        archive_path,
        max_entries=settings.max_archive_entries,
        max_uncompressed_bytes=settings.max_archive_uncompressed_bytes,
    )
    with zipfile.ZipFile(archive_path) as archive:
        grouped: dict[str, dict[str, zipfile.ZipInfo]] = {}
        for member in archive.infolist():
            root, _, relative = member.filename.partition("/")
            if root not in snapshot_ids or not relative or is_operational_storage_name(relative.split("/", 1)[0]):
                raise ValueError(f"Unexpected catalogue export member '{member.filename}'.")
            grouped.setdefault(root, {})[relative] = member
        for snapshot_id in sorted(snapshot_ids):
            members = grouped.get(snapshot_id, {})
            metadata = members.get(settings.json_filename)
            if metadata is None:
                raise ValueError(f"Catalogue export is missing metadata for snapshot '{snapshot_id}'.")
            snapshot = SnapshotJsonCodec.decode(archive.read(metadata).decode("utf-8"))
            if snapshot.id != snapshot_id:
                raise ValueError(f"Archived snapshot ID does not match its directory '{snapshot_id}'.")
            validate_archived_associations(archive, snapshot, members)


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
