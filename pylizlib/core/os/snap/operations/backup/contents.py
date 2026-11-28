"""Check the captured contents of a snapshot in a closed ZIP."""

import hashlib
from collections.abc import Mapping
from zipfile import ZipFile, ZipInfo

from pylizlib.core.os.snap.domain import Snapshot
from pylizlib.core.os.snap.integrity import IntegrityManifest, assert_manifest_matches


def validate_archived_associations(archive: ZipFile, snapshot: Snapshot, members: Mapping[str, ZipInfo]) -> None:
    """Require every association root and match archived bytes to available manifests.

    Args:
        archive (ZipFile): Open archive that passed structural and size validation.
        snapshot (Snapshot): Snapshot model decoded from the archive.
        members (Mapping[str, ZipInfo]): ZIP entries keyed by their names relative to the snapshot root.

    Returns:
        None: When the archive contains the expected association trees.

    Raises:
        FileNotFoundError: A declared association directory is missing.
        SnapshotIntegrityError: An association with a manifest contains different bytes or entries.
    """
    observed: dict[str, IntegrityManifest] = {}
    for association in snapshot.directories:
        root = association.directory_name
        if f"{root}/" not in members:
            raise FileNotFoundError(f"Snapshot backup is missing association directory '{root}'.")
        if association.integrity_manifest is not None:
            observed[root] = {".": {"type": "directory", "size": 0, "sha256": None}}

    for name, member in members.items():
        root, _, relative_path = name.rstrip("/").partition("/")
        if root not in observed or not relative_path:
            continue
        if member.is_dir():
            observed[root][relative_path] = {"type": "directory", "size": 0, "sha256": None}
        else:
            with archive.open(member) as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            observed[root][relative_path] = {"type": "file", "size": member.file_size, "sha256": digest}

    for association in snapshot.directories:
        if association.integrity_manifest is not None:
            assert_manifest_matches(association.integrity_manifest, observed[association.directory_name])
