"""Verify backup contents and their correspondence with local or staged files."""

import hashlib
import json
import stat
import zipfile
from pathlib import Path

from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.copy_strategy import SourceChangedError
from pylizlib.core.os.snap.operations.backup.associations import association_identities
from pylizlib.core.os.snap.operations.backup.contents import validate_archived_associations
from pylizlib.core.os.snap.operations.backup_manifest import BACKUP_MANIFEST_NAME, parse_backup_manifest
from pylizlib.core.os.snap.storage.metadata import SnapshotJsonCodec
from pylizlib.core.os.snap.storage.tree import iter_tree_entries_strict


def validate_snapshot_backup(archive_path: Path, metadata_filename: str) -> None:
    """Check the identity and captured association contents of an SD backup.

    Args:
        archive_path (Path): Completed private ZIP that passed member validation.
        metadata_filename (str): Name of the snapshot JSON member.

    Returns:
        None: The archive's snapshot metadata, backup manifest and captured bytes agree.

    Raises:
        FileNotFoundError: A declared association directory is missing.
        SnapshotIntegrityError: Archived content differs from a captured manifest.
        ValueError: Snapshot identity or association metadata differs across archive members.
    """
    with zipfile.ZipFile(archive_path) as archive:
        snapshot = SnapshotJsonCodec.decode(archive.read(metadata_filename).decode("utf-8"))
        manifest = parse_backup_manifest(json.loads(archive.read(BACKUP_MANIFEST_NAME)))
        if snapshot.id != manifest.snapshot_id or association_identities(snapshot.directories) != association_identities(manifest.associations):
            raise ValueError("Snapshot-directory metadata does not match the backup manifest.")

        members = {member.filename: member for member in archive.infolist()}
        validate_archived_associations(archive, snapshot, members)


def verify_displaced_sources(archive_path: Path | None, displaced: dict[str, Path], *, merge: bool = False, subject: str = "Install destination") -> None:
    """Compare displaced directories or merge entries with their restorable ZIP members.

    Args:
        archive_path (Path | None): Published backup, omitted only when no destinations existed.
        displaced (dict[str, Path]): Archived root names mapped to the journal's saved copies.
        merge (bool): In merge mode, each root name includes the replaced top-level child.
        subject (str): Name of the affected directory in discrepancy messages.

    Returns:
        None: Every displaced file and directory is backed up.

    Raises:
        SourceChangedError: The displaced entries differ from the completed archive.
        OSError: The archive or a displaced entry cannot be verified.
    """
    if not displaced:
        return
    if archive_path is None:
        raise SourceChangedError("Install destinations appeared after the pre-install backup was prepared.")

    paths = dict(displaced)
    for member_root, source_root in displaced.items():
        assert_no_link_components(source_root)
        if source_root.is_dir():
            for entry in iter_tree_entries_strict(source_root):
                paths[f"{member_root}/{entry.relative_to(source_root).as_posix()}"] = entry

    depth = 2 if merge else 1
    with zipfile.ZipFile(archive_path) as archive:
        for member in archive.infolist():
            name = member.filename.rstrip("/")
            root = "/".join(name.split("/", depth)[:depth])
            if root not in displaced:
                continue
            source = paths.pop(name, None)
            if source is None or source.is_dir() != member.is_dir():
                raise SourceChangedError(f"{subject} changed after backup: '{name}'.")
            if member.is_dir():
                continue
            info = source.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_size != member.file_size:
                raise SourceChangedError(f"{subject} changed after backup: '{name}'.")
            with source.open("rb") as current_file, archive.open(member) as backed_up_file:
                if hashlib.file_digest(current_file, "sha256").digest() != hashlib.file_digest(backed_up_file, "sha256").digest():
                    raise SourceChangedError(f"{subject} changed after backup: '{name}'.")
    if paths:
        raise SourceChangedError(f"{subject} changed after backup: '{next(iter(paths))}'.")


def validate_staged_restore_paths(source: Path, staged: Path) -> None:
    """Check that copying to the target volume retained every archived name.

    Args:
        source (Path): Extracted archive tree.
        staged (Path): Private copy on the target volume.

    Returns:
        None: Both trees contain the same relative paths.

    Raises:
        ValueError: The staged copy has a different set of relative paths.
    """
    expected = {path.relative_to(source).as_posix() for path in iter_tree_entries_strict(source)}
    actual = {path.relative_to(staged).as_posix() for path in iter_tree_entries_strict(staged)}
    if actual != expected:
        raise ValueError(f"Restore staging changed archived paths on the target volume: {sorted(expected - actual)[:5]}.")
