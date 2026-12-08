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
    """Normalize native SMB mount spelling while retaining the share path.

    Args:
        filesystem (str): Native filesystem label returned by the host.
        source (str): Device or server/share string reported by the mount table.

    Returns:
        tuple[str, str]: Normalized protocol and source used for identity comparison.
    """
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
    """Expected protocol, share source, and persistent catalogue UUID.

    Attributes:
        filesystem (str): Native filesystem or protocol label for the selected share.
        source (str): Expected server/share or NFS export path.
        catalogue_id (UUID): Persistent UUID stored in the catalogue identity marker.
    """

    filesystem: str
    source: str
    catalogue_id: UUID

    @classmethod
    def provision(cls, root: Path, *, filesystem: str, source: str) -> "RemoteCatalogueIdentity":
        """Provision the marker and sidecars on an existing, verified share.

        Existing sidecars keep their permissions. Server ACLs and the process umask
        determine the actual access granted to other clients.

        Args:
            root (Path): Existing mounted share directory selected for the catalogue.
            filesystem (str): Native filesystem or protocol label observed at ``root``.
            source (str): Server/share or export path observed at ``root``.

        Returns:
            RemoteCatalogueIdentity: Verified protocol, source, and persisted catalogue UUID.

        Raises:
            OSError: The share identity cannot be verified or catalogue sidecars cannot be provisioned.
        """
        expected = cls(filesystem, source, UUID(int=0))
        with catalogue_access(root, verify_root=expected.verify_mount, provision=True):
            identifier = stable_identity(root / CATALOGUE_ID_FILENAME)
            return cls(filesystem, source, UUID(identifier))

    def verify_mount(self, root: Path) -> None:
        """Require the configured share before performing catalogue I/O.

        Args:
            root (Path): Mounted catalogue directory whose source should be checked.

        Returns:
            None: The path resolves to the configured existing share.

        Raises:
            RemoteCatalogueUnavailable: The configured directory is absent or inaccessible.
            RemoteShareMismatch: A different share is mounted at the configured path.
            RemoteIdentityUnavailable: The host cannot determine the mounted source.
        """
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
        """Require the mounted share and existing catalogue marker.

        Args:
            root (Path): Mounted catalogue directory whose identity should be checked.

        Returns:
            None: The mount and persisted catalogue UUID match this identity.

        Raises:
            RemoteCatalogueUnavailable: The configured directory is absent or inaccessible.
            RemoteShareMismatch: A different share is mounted at the configured path.
            RemoteCatalogueMismatch: The marker is absent or contains a different UUID.
            RemoteIdentityUnavailable: The mount or identity marker cannot be read safely.
        """
        self.verify_mount(root)
        try:
            actual = SnapshotSerializer.read_text(root / CATALOGUE_ID_FILENAME)
        except FileNotFoundError as error:
            raise RemoteCatalogueMismatch("The remote catalogue has no identity marker.") from error
        except (OSError, ValueError) as error:
            raise RemoteIdentityUnavailable("The remote catalogue identity cannot be read safely.") from error
        if actual != self.catalogue_id.hex:
            raise RemoteCatalogueMismatch("The mounted directory has a different catalogue identity.")
