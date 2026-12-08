"""Explicit remote catalogue identity and availability policy."""

import re
import subprocess
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from pylizlib.core.os.filesystem.mounts import get_mount_identity
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.client_state import stable_identity
from pylizlib.core.os.snap.storage.coordination import catalogue_access
from pylizlib.core.os.snap.storage.paths import CATALOGUE_ID_FILENAME


class RemoteCatalogueError(OSError):
    """The configured remote catalogue could not be verified."""


class RemoteCatalogueUnavailable(RemoteCatalogueError):
    """The catalogue directory is absent or inaccessible."""


class RemoteShareMismatch(RemoteCatalogueError):
    """The configured path resolves to another filesystem source."""


class RemoteCatalogueMismatch(RemoteCatalogueError):
    """The remote directory does not contain the expected catalogue ID."""


class RemoteIdentityUnavailable(RemoteCatalogueError):
    """The host cannot establish the mount identity."""


def _share_key(filesystem: str, source: str) -> tuple[str, str]:
    """Normalize native SMB mount spelling while retaining the share path."""
    filesystem = filesystem.casefold()
    if filesystem in {"smb", "smbfs", "cifs"}:
        source = source.replace("\\", "/").rstrip("/")
        source = re.sub(r"^//[^/]*@", "//", source)
        return "smb", source.casefold()
    if filesystem in {"nfs", "nfs4"}:
        return "nfs", source.rstrip("/")
    return filesystem, source


@dataclass(frozen=True)
class RemoteCatalogueIdentity:
    """Expected protocol, share source, and persistent catalogue UUID."""

    filesystem: str
    source: str
    catalogue_id: UUID

    @classmethod
    def provision(cls, root: Path, *, filesystem: str, source: str) -> "RemoteCatalogueIdentity":
        """Provision the marker and sidecars on an existing, verified share.

        Existing sidecars keep their permissions. Server ACLs and the process umask
        determine the actual access granted to other clients.
        """
        expected = cls(filesystem, source, UUID(int=0))
        with catalogue_access(root, verify_root=expected.verify_mount, provision=True):
            identifier = stable_identity(root / CATALOGUE_ID_FILENAME)
            return cls(filesystem, source, UUID(identifier))

    def verify_mount(self, root: Path) -> None:
        """Require the configured share before performing catalogue I/O."""
        if not root.is_absolute():
            raise RemoteCatalogueUnavailable("The remote catalogue path must be absolute.")
        try:
            root.stat()
            if not root.is_dir():
                raise NotADirectoryError(root)
        except OSError as error:
            raise RemoteCatalogueUnavailable(f"The remote catalogue directory is unavailable: '{root}'.") from error
        try:
            observed = get_mount_identity(root)
        except (OSError, subprocess.SubprocessError) as error:
            raise RemoteIdentityUnavailable(f"Cannot identify the share for '{root}'.") from error
        if _share_key(observed.filesystem, observed.source) != _share_key(self.filesystem, self.source):
            raise RemoteShareMismatch(f"Expected {self.filesystem} share '{self.source}' at '{root}'.")

    def verify(self, root: Path) -> None:
        """Require the mounted share and existing catalogue marker."""
        self.verify_mount(root)
        try:
            actual = SnapshotSerializer.read_text(root / CATALOGUE_ID_FILENAME)
        except FileNotFoundError as error:
            raise RemoteCatalogueMismatch("The remote catalogue has no identity marker.") from error
        except (OSError, ValueError) as error:
            raise RemoteIdentityUnavailable("The remote catalogue identity cannot be read safely.") from error
        if actual != self.catalogue_id.hex:
            raise RemoteCatalogueMismatch("The mounted directory has a different catalogue identity.")
