"""Stage delegated copies and describe their optional metadata capability."""

from __future__ import annotations

from collections.abc import Callable, Mapping, MutableMapping
from pathlib import Path
from typing import TYPE_CHECKING, Protocol, runtime_checkable

from pylizlib.core.os.snap.callbacks import CopyProgressCallback, MessageCallback
from pylizlib.core.os.snap.integrity import IntegrityManifest, ManifestEntry

if TYPE_CHECKING:
    from pylizlib.core.os.snap.copy_strategy import DirectoryCopyStrategy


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


def copy_delegate_to_stage(
    delegate: DirectoryCopyStrategy,
    source: Path,
    staged: Path,
    progress_callback: CopyProgressCallback | None,
    message_callback: MessageCallback | None,
    *,
    manifest: MutableMapping[str, ManifestEntry] | None,
) -> Path:
    """Invoke a copy delegate with the arguments needed for this attempt.

    Args:
        delegate (DirectoryCopyStrategy): Strategy writing the staging tree.
        source (Path): Source tree selected by the caller.
        staged (Path): Destination for the private staged copy.
        progress_callback (CopyProgressCallback | None): Copy progress observer.
        message_callback (MessageCallback | None): Copy status observer.
        manifest (MutableMapping[str, ManifestEntry] | None): Capture output, if requested. None uses the legacy
            four-positional-argument delegate call.

    Returns:
        Path: Staging path returned by the delegate.
    """
    if manifest is None:
        return delegate.copy_directory(source, staged, progress_callback, message_callback)
    return delegate.copy_directory(source, staged, progress_callback, message_callback, manifest=manifest)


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


MetadataCopier = Callable[[Path, Path], None]


@runtime_checkable
class MetadataCopyCapability(Protocol):
    """Opt into metadata copying while the delegate owns its stable source lifetime."""

    def copy_directory_with_metadata(
        self,
        source: Path,
        destination: Path,
        progress_callback: CopyProgressCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        metadata_copier: MetadataCopier,
        manifest: MutableMapping[str, dict[str, str | int | None]] | None = None,
        expected_manifest: Mapping[str, dict[str, str | int | None]] | None = None,
    ) -> Path:
        """Copy content and apply metadata before releasing a stable source.

        Args:
            source (Path): Requested source tree.
            destination (Path): Absent destination published only on success.
            progress_callback (CopyProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Per-file status observer.
            metadata_copier (MetadataCopier): Hook called with the actual stable source and completed staging tree
                while that source remains valid.
            manifest (MutableMapping[str, dict[str, str | int | None]] | None): Optional mutable captured-integrity
                output, replaced only on successful copy. expected_manifest can still require verification when this
                is None.
            expected_manifest (Mapping[str, dict[str, str | int | None]] | None): Expected content to verify before
                publishing.

        Returns:
            Path: Final destination after content and metadata complete.

        Raises:
            Exception: Copy, verification, metadata and observer failures propagate; implementations remove their
                partial destination.
        """
        ...
