"""Check copy destinations and publish completed staged trees."""

from collections.abc import MutableMapping
from pathlib import Path

from pylizlib.core.os.snap.integrity import IntegrityManifest, ManifestEntry


def require_absent_copy_destination(destination: Path, *, after_copy: bool = False) -> None:
    """Reject an existing destination, including a dangling link.

    Args:
        destination (Path): Copy target that must be absent.
        after_copy (bool): Whether the check follows staging and reports a destination that appeared during copying.

    Returns:
        None: The destination is absent.

    Raises:
        FileExistsError: The destination path is occupied.
    """
    if destination.exists() or destination.is_symlink():
        reason = "was created during copying." if after_copy else "already exists."
        raise FileExistsError(f"Copy destination '{destination}' {reason}")


def publish_staged_copy(
    staged: Path,
    destination: Path,
    *,
    manifest: MutableMapping[str, ManifestEntry] | None,
    observed: IntegrityManifest | None,
) -> None:
    """Rename the prepared copy and then expose its captured manifest.

    Args:
        staged (Path): Completed staging tree after the strategy's validation.
        destination (Path): Final target checked by the calling strategy.
        manifest (MutableMapping[str, ManifestEntry] | None): Caller-owned output mapping to update after publication.
        observed (IntegrityManifest | None): Manifest captured while writing the staged copy.

    Returns:
        None: The copy has been published and any output manifest has been updated.
    """
    staged.rename(destination)
    if manifest is not None:
        manifest.clear()
        manifest.update(observed or {})
