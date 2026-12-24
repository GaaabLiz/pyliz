"""Persist a catalogue-local identity for each published snapshot incarnation.

The token lives alongside client mappings, outside portable snapshot metadata
and archives. Snapshot creation, duplication, import and restore assign a fresh
identity in an existing staged client-mapping directory before publication.
Other snapshots acquire an identity when explicitly requested under access.
"""

import re
from pathlib import Path
from uuid import uuid4

from pylizlib.core.os.filesystem.atomic import AtomicFile
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.storage.coordination import verify_catalogue_publication
from pylizlib.core.os.snap.storage.metadata import MetadataFile
from pylizlib.core.os.snap.storage.paths import CLIENT_PATHS_DIRECTORY

_IDENTITY_FILE = ".snapshot-instance"


def _directory(root: Path) -> Path:
    """Return the checked shared client-mapping directory, creating it if needed.

    Args:
        root (Path): Snapshot tree whose client-mapping directory is being accessed.

    Returns:
        Path: Existing or newly created shared client-mapping directory.
    """
    verify_catalogue_publication()
    directory = Path(root) / CLIENT_PATHS_DIRECTORY
    assert_no_link_components(directory)

    # Match ClientPaths.write so a shared catalogue's umask and ACLs apply.
    directory.mkdir(exist_ok=True)
    assert_no_link_components(directory)
    if not directory.is_dir():
        raise ValueError("Snapshot identity directory is not a directory.")
    return directory


def read_snapshot_identity(root: Path) -> str | None:
    """Read an existing token without provisioning a missing one.

    Args:
        root (Path): Existing snapshot tree under catalogue access.

    Returns:
        str | None: Valid identity, or None if absent.

    Raises:
        ValueError: The identity is malformed or an unsafe path is encountered.
    """
    path = Path(root) / CLIENT_PATHS_DIRECTORY / _IDENTITY_FILE
    assert_no_link_components(path)
    try:
        value = AtomicFile.read_bytes(path).decode("ascii")
    except FileNotFoundError:
        return None
    except UnicodeError as error:
        raise ValueError("Snapshot identity is malformed.") from error
    if not re.fullmatch(r"[0-9a-f]{32}", value):
        raise ValueError("Snapshot identity is malformed.")
    return value


def ensure_snapshot_identity(root: Path) -> str:
    """Provision a missing legacy identity while the caller owns catalogue access.

    Args:
        root (Path): Existing snapshot tree protected by its catalogue lock.

    Returns:
        str: Existing or newly persisted identity.
    """
    existing = read_snapshot_identity(root)
    if existing is not None:
        return existing
    directory = _directory(root)
    identity = uuid4().hex
    MetadataFile.write_bytes(directory / _IDENTITY_FILE, identity.encode("ascii"))
    return identity


def reset_staged_snapshot_identity(root: Path) -> str:
    """Assign a fresh token to a private, unpublished snapshot staging tree.

    Args:
        root (Path): Transaction-owned staging directory.

    Returns:
        str: Fresh identity that will travel with the published tree.
    """
    directory = _directory(root)
    path = directory / _IDENTITY_FILE
    assert_no_link_components(path)
    path.unlink(missing_ok=True)
    identity = uuid4().hex
    MetadataFile.write_bytes(path, identity.encode("ascii"))
    return identity
