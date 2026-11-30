"""Write and verify a ZIP of the catalogue's stored snapshots."""

import zipfile
from collections.abc import Callable, Iterator
from functools import partial
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import Snapshot, SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_detail, report_phase, with_operation_feedback
from pylizlib.core.os.snap.operations.backup.contents import validate_archived_associations
from pylizlib.core.os.snap.storage.archives import validate_zip_archive, write_verified_zip
from pylizlib.core.os.snap.storage.metadata import SnapshotJsonCodec
from pylizlib.core.os.snap.storage.paths import get_snapshot_path, is_operational_storage_name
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
    destination_path.mkdir(parents=True, exist_ok=True)
    zip_path = destination_path.joinpath(file_name)
    snapshots = read_snapshots()
    if not snapshots:
        logger.warning("Catalogue is empty. Nothing to export.")
        return None

    validate = partial(_validate_catalogue_export, settings=settings, snapshot_ids={snapshot.id for snapshot in snapshots})
    report_phase(SnapshotOperationPhase.BACKING_UP)
    return write_verified_zip(zip_path, _export_members(path_catalogue, snapshots), with_operation_feedback(None, report_detail), validate=validate)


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
            yield tree_entry, tree_entry.relative_to(snapshot_dir.parent)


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
