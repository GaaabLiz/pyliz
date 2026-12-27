"""Public copy strategy contracts and compatibility exports."""

from __future__ import annotations

import os
import shutil
import stat
import tempfile
from abc import ABC, abstractmethod
from collections.abc import Mapping, MutableMapping
from enum import Enum
from pathlib import Path
from typing import ContextManager

from pylizlib.core.os.filesystem.fingerprints import fingerprint_tree
from pylizlib.core.os.filesystem.metadata import TreeMetadataCopier, copy_extended_attributes, copy_posix_owner_group
from pylizlib.core.os.filesystem.tree import is_excluded_source_entry
from pylizlib.core.os.snap.callbacks import CopyProgressCallback, MessageCallback
from pylizlib.core.os.snap.callbacks import CopyProgressCallback as ProgressCallback
from pylizlib.core.os.snap.copying.session import _FileCopySession
from pylizlib.core.os.snap.copying.staging import MetadataCopier, MetadataCopyCapability, copy_delegate_to_stage, publish_staged_copy, require_absent_copy_destination
from pylizlib.core.os.snap.integrity import IntegrityManifest, assert_manifest_matches, validate_integrity_manifest
from pylizlib.core.os.snap.storage.tree import assert_destination_outside_source, assert_no_symlinks, is_link_or_junction
from pylizlib.core.os.windows.security import copy_security
from pylizlib.core.os.windows.streams import copy_streams


class SourceChangedError(RuntimeError):
    """Raised when the source tree changes during each verified copy attempt."""


class CopyMetadataMode(str, Enum):
    """Select the metadata fidelity used while copying snapshot trees."""

    BASIC = "basic"
    EXTENDED = "extended"


class DirectoryCopyStrategy(ABC):
    """Common contract for copying a source directory into a new destination.

    Implementations must create ``destination`` on success and remove their
    partial destination if copying fails. The destination must not exist when
    the method starts. When ``manifest`` is supplied, implementations record
    files as they copy them; when ``expected_manifest`` is supplied, they must
    reject the copy before publishing if any path, type, size, or hash differs.
    Snapshot trees use one link policy: symlinks and junctions are rejected,
    never followed or silently omitted.
    """

    @abstractmethod
    def copy_directory(
        self,
        source: Path,
        destination: Path,
        progress_callback: ProgressCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        manifest: MutableMapping[str, dict[str, str | int | None]] | None = None,
        expected_manifest: Mapping[str, dict[str, str | int | None]] | None = None,
    ) -> Path:
        """Copy a tree, optionally recording or validating its content manifest.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.
            progress_callback (ProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            manifest (MutableMapping[str, dict[str, str | int | None]] | None): Optional mutable captured-integrity
                output, replaced only on successful copy. expected_manifest can still require verification when this
                is None.
            expected_manifest (Mapping[str, dict[str, str | int | None]] | None): Previously captured integrity
                mapping to verify before publishing; None disables this comparison.

        Returns:
            Path: Final destination after successful content verification/publication. Any supplied output manifest is
                updated only on success.
        """


def _remove_tree(path: Path) -> None:
    """Remove only the named entry, never follow a symlink at its root.

    Args:
        path (Path): Native filesystem entry operated on by this method.

    Returns:
        None: No return value.
    """
    if path.is_symlink():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


class SourceSnapshotProvider(ABC):
    """Adapter for a filesystem, server, or application snapshot facility."""

    @abstractmethod
    def create_snapshot(self, source: Path) -> ContextManager[Path]:
        """Yield a stable point-in-time directory for ``source``.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.

        Returns:
            ContextManager[Path]: Context manager yielding an immutable or writer-quiesced directory for the whole
                context. The provider owns its lifetime and consistency guarantee.
        """


class SequentialFileCopyStrategy(DirectoryCopyStrategy):
    """Copy files in sequence, preserving the library's current default."""

    def copy_directory(
        self,
        source: Path,
        destination: Path,
        progress_callback: ProgressCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        manifest: MutableMapping[str, dict[str, str | int | None]] | None = None,
        expected_manifest: Mapping[str, dict[str, str | int | None]] | None = None,
    ) -> Path:
        """Copy to a new destination, recording/verifying content before success.

        Per-call counters live in a session; failures remove only this destination.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.
            progress_callback (ProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            manifest (MutableMapping[str, dict[str, str | int | None]] | None): Optional mutable captured-integrity
                output, replaced only on successful copy. expected_manifest can still require verification when this
                is None.
            expected_manifest (Mapping[str, dict[str, str | int | None]] | None): Previously captured integrity
                mapping to verify before publishing; None disables this comparison.

        Returns:
            Path: Final destination after successful content verification/publication. Any supplied output manifest is
                updated only on success.

        Raises:
            NotADirectoryError: A required real directory is missing, is a link, or has another entry type.
            FileExistsError: A destination or generated staging name already exists or changes before publication.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
        """

        # Validate source and destination before creating any owned staging entry.
        source = Path(source)
        destination = Path(destination)
        if not source.is_dir():
            raise NotADirectoryError(f"Copy source '{source}' is not a directory.")
        require_absent_copy_destination(destination)

        # Fail before creating staging if any link, including a dangling one,
        # could be followed by the copy operation.
        assert_no_symlinks(source)
        destination.parent.mkdir(parents=True, exist_ok=True)

        # Hash only when requested; scan byte totals only for an active progress observer.
        capture_integrity = manifest is not None or expected_manifest is not None
        if expected_manifest is not None:
            validate_integrity_manifest(dict(expected_manifest))
        observed: IntegrityManifest | None = {".": {"type": "directory", "size": 0, "sha256": None}} if capture_integrity else None
        total_bytes = self._total_bytes(source) if progress_callback else 0
        session = _FileCopySession(destination, capture_integrity, observed, total_bytes, progress_callback, message_callback)

        # The destination belongs to this call and is removed if any copy phase fails.
        try:
            destination.mkdir()
            with os.scandir(source) as entries:
                for entry in entries:
                    source_item = Path(entry.path)
                    if is_excluded_source_entry(source_item):
                        continue
                    mode = entry.stat(follow_symlinks=False).st_mode
                    if stat.S_ISLNK(mode) or is_link_or_junction(source_item):
                        raise ValueError(f"Directory copy does not accept symbolic links: '{source_item}'.")
                    destination_item = destination / entry.name

                    # Preserve a newly introduced link in staging rather
                    # than following it; the post-copy tree check rejects it.
                    if stat.S_ISDIR(mode):
                        shutil.copytree(
                            source_item,
                            destination_item,
                            symlinks=True,
                            copy_function=session.copy_file,
                            ignore=lambda directory, names: [name for name in names if is_excluded_source_entry(Path(directory) / name)],
                        )
                    elif stat.S_ISREG(mode):
                        session.copy_file(str(source_item), str(destination_item))
                    else:
                        raise ValueError(f"Directory copy does not accept special file '{source_item}'.")

            # Reject links introduced during copying before validating or returning content.
            assert_no_symlinks(destination)
            if capture_integrity:
                assert observed is not None

                session.record_directories()
                validate_integrity_manifest(observed)
                if expected_manifest is not None:
                    assert_manifest_matches(dict(expected_manifest), observed)
            session.finish()
            if capture_integrity and manifest is not None:
                assert observed is not None
                manifest.clear()
                manifest.update(observed)
        except Exception:
            _remove_tree(destination)
            raise
        return destination

    @staticmethod
    def _total_bytes(source: Path) -> int:
        """Count source file bytes for progress, propagating walk and stat failures.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.

        Returns:
            int: Sum of file byte sizes used as a progress estimate; scanning errors are not ignored.
        """

        def raise_walk_error(error: OSError) -> None:
            """Propagate a walk failure instead of treating an incomplete scan as success.

            Args:
                error (OSError): Original failure to propagate or preserve as the cause of a rollback failure.

            Returns:
                None: No return value.
            """
            raise error

        total = 0

        # os.walk does not descend into symlink directories unless asked.
        for current, directories, files in os.walk(source, onerror=raise_walk_error):
            directories[:] = [name for name in directories if not (Path(current) / name).is_symlink() and not is_excluded_source_entry(Path(current) / name)]
            for name in files:
                path = Path(current) / name
                if not is_excluded_source_entry(path):
                    total += path.stat().st_size
        return total


class VerifiedFileCopyStrategy(DirectoryCopyStrategy):
    """Retry a sequential copy when a content-hash manifest changes.

    This detects changes visible between the pre-copy and post-copy scans and
    refuses to publish after repeated changes. It is not a filesystem snapshot:
    an ABA change or a writer coordinated with the scans can evade detection.
    Use ``ProviderSnapshotCopyStrategy`` for a source frozen by the filesystem,
    server, or application.

    Attributes:
        max_attempts (int): Positive retry count for source-fingerprint verification; non-integer and sub-one
            values are rejected.
        delegate (DirectoryCopyStrategy): Content-copy strategy retained by reference, preserving its consistency
            and callback contract.
    """

    def __init__(self, max_attempts: int = 3, delegate: DirectoryCopyStrategy | None = None):
        """Configure the attempt limit and delegate; keep the default sequential copier.

        Args:
            max_attempts (int): Positive retry count for source-fingerprint verification; non-integer and sub-one
                values are rejected.
            delegate (DirectoryCopyStrategy | None): Content-copy strategy retained by reference, preserving its
                consistency and callback contract.

        Returns:
            None: No return value.

        Raises:
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
        """
        if type(max_attempts) is not int or max_attempts < 1:
            raise ValueError("max_attempts must be a positive integer.")
        self.max_attempts = max_attempts
        if delegate:
            self.delegate = delegate
        else:
            self.delegate = SequentialFileCopyStrategy()

    def copy_directory(
        self,
        source: Path,
        destination: Path,
        progress_callback: ProgressCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        manifest: MutableMapping[str, dict[str, str | int | None]] | None = None,
        expected_manifest: Mapping[str, dict[str, str | int | None]] | None = None,
    ) -> Path:
        """Publish only when source fingerprints agree before and after a copy.

        Retry source changes up to max_attempts; propagate other errors as before.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.
            progress_callback (ProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            manifest (MutableMapping[str, dict[str, str | int | None]] | None): Optional mutable captured-integrity
                output, replaced only on successful copy. expected_manifest can still require verification when this
                is None.
            expected_manifest (Mapping[str, dict[str, str | int | None]] | None): Previously captured integrity
                mapping to verify before publishing; None disables this comparison.

        Returns:
            Path: Final destination after successful content verification/publication. Any supplied output manifest is
                updated only on success.

        Raises:
            FileExistsError: A destination or generated staging name already exists or changes before publication.
            SourceChangedError: Source fingerprints differ through every configured verified-copy attempt.
        """
        source = Path(source)
        destination = Path(destination)
        require_absent_copy_destination(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)

        for attempt in range(1, self.max_attempts + 1):
            before = self._manifest(source)
            with tempfile.TemporaryDirectory(prefix=".verified_copy_", dir=destination.parent) as temporary_directory:
                staged = Path(temporary_directory) / "copy"
                attempt_manifest: IntegrityManifest | None = {} if manifest is not None or expected_manifest is not None else None
                copy_delegate_to_stage(self.delegate, source, staged, progress_callback, message_callback, manifest=attempt_manifest)
                after = self._manifest(source)
                if before == after:
                    if expected_manifest is not None:
                        assert_manifest_matches(dict(expected_manifest), attempt_manifest or {})
                    require_absent_copy_destination(destination, after_copy=True)
                    assert_no_symlinks(staged)
                    publish_staged_copy(staged, destination, manifest=manifest, observed=attempt_manifest)
                    return destination
            if attempt < self.max_attempts and message_callback:
                message_callback(f"Sorgente modificata durante la copia; nuovo tentativo {attempt + 1}/{self.max_attempts}.")

        raise SourceChangedError(f"Source '{source}' changed during all {self.max_attempts} copy attempts.")

    @staticmethod
    def _manifest(root: Path) -> dict[str, tuple[str, int | str]]:
        """Fingerprint source files and directories, rejecting links and special files.

        This scan representation is distinct from the persisted integrity manifest.

        Args:
            root (Path): Root directory for the tree operation; link and existence policy is described above.

        Returns:
            dict[str, tuple[str, int | str]]: Relative path fingerprint: directories map to (directory, 0), files to
                (SHA-256 hex digest, byte size).
        """
        return fingerprint_tree(root)


class ExtendedMetadataCopyStrategy(DirectoryCopyStrategy):
    """Decorate a copy strategy with strict, platform-supported metadata copying.

    The delegate continues to copy file contents and standard metadata. This
    strategy additionally restores the copied root directory metadata, owner
    and group where available, extended attributes (including Linux ACL
    attributes), Windows owner/group/DACL and alternate data streams, and
    hard-link relationships that exist within the copied tree. Missing runtime/source xattr support is skipped under the existing policy.
    Failures copying exposed attributes or other required metadata abort instead
    of silently publishing a weaker result. Filesystem-specific metadata outside these APIs cannot be promised.

    Attributes:
        delegate (DirectoryCopyStrategy): Content-copy strategy retained by reference, preserving its consistency
            and callback contract.
    """

    def __init__(self, delegate: DirectoryCopyStrategy):
        """Wrap one directory copy strategy without changing its content policy.

        Args:
            delegate (DirectoryCopyStrategy): Content-copy strategy retained by reference, preserving its consistency
                and callback contract.

        Returns:
            None: No return value.

        Raises:
            TypeError: An argument or mutable model field has a type rejected by this contract.
        """
        if not isinstance(delegate, DirectoryCopyStrategy):
            raise TypeError("delegate must implement DirectoryCopyStrategy.")
        self.delegate = delegate

    def copy_directory(
        self,
        source: Path,
        destination: Path,
        progress_callback: ProgressCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        manifest: MutableMapping[str, dict[str, str | int | None]] | None = None,
        expected_manifest: Mapping[str, dict[str, str | int | None]] | None = None,
    ) -> Path:
        """Stage the delegate copy, enrich metadata, then publish it as a unit.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.
            progress_callback (ProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            manifest (MutableMapping[str, dict[str, str | int | None]] | None): Optional mutable captured-integrity
                output, replaced only on successful copy. expected_manifest can still require verification when this
                is None.
            expected_manifest (Mapping[str, dict[str, str | int | None]] | None): Previously captured integrity
                mapping to verify before publishing; None disables this comparison.

        Returns:
            Path: Final destination after successful content verification/publication. Any supplied output manifest is
                updated only on success.

        Raises:
            FileExistsError: A destination or generated staging name already exists or changes before publication.

        Notes:
            A delegate advertising MetadataCopyCapability applies metadata inside its own stable-source lifetime.
            Other delegates retain the existing live-source metadata pass. Unsupported required metadata copying fails
            rather than silently weakening the result.
        """
        source = Path(source)
        destination = Path(destination)
        require_absent_copy_destination(destination)
        assert_destination_outside_source(source, destination)
        assert_no_symlinks(source)
        destination.parent.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix=".extended_metadata_", dir=destination.parent) as temporary_directory:
            staged = Path(temporary_directory) / "copy"
            staged_manifest = {} if manifest is not None else None
            supports_metadata_copy = isinstance(self.delegate, MetadataCopyCapability)
            if supports_metadata_copy:
                self.delegate.copy_directory_with_metadata(
                    source,
                    staged,
                    progress_callback,
                    message_callback,
                    manifest=staged_manifest,
                    expected_manifest=expected_manifest,
                    metadata_copier=self._preserve_metadata,
                )
            else:
                self.delegate.copy_directory(
                    source,
                    staged,
                    progress_callback,
                    message_callback,
                    manifest=staged_manifest,
                    expected_manifest=expected_manifest,
                )
            if not supports_metadata_copy:
                self._preserve_metadata(source, staged)
            require_absent_copy_destination(destination, after_copy=True)
            publish_staged_copy(staged, destination, manifest=manifest, observed=staged_manifest)
        return destination

    @staticmethod
    def _copy_extended_attributes(source: Path, destination: Path) -> None:
        """Copy every extended attribute exposed by the local Python runtime.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.

        Returns:
            None: No return value.
        """
        copy_extended_attributes(source, destination)

    @staticmethod
    def _copy_posix_owner_group(source: Path, destination: Path) -> None:
        """Copy POSIX ownership when the caller has the required privilege.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.

        Returns:
            None: No return value.
        """
        copy_posix_owner_group(source, destination)

    @staticmethod
    def _copy_windows_security(source: Path, destination: Path) -> None:
        """Copy the Windows owner, group and discretionary access control list.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.

        Returns:
            None: No return value.
        """
        copy_security(source, destination)

    @staticmethod
    def _copy_windows_streams(source: Path, destination: Path) -> None:
        """Copy NTFS alternate data streams exposed by FindFirstStreamW.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.

        Returns:
            None: No return value.
        """
        copy_streams(source, destination)

    @classmethod
    def _preserve_metadata(cls, source: Path, destination: Path) -> None:
        """Apply extended metadata to a fully copied, link-free staging tree.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.

        Returns:
            None: No return value.
        """
        TreeMetadataCopier(
            owner_group=cls._copy_posix_owner_group, attributes=cls._copy_extended_attributes, windows_streams=cls._copy_windows_streams, windows_security=cls._copy_windows_security
        ).preserve(source, destination)


class ProviderSnapshotCopyStrategy(DirectoryCopyStrategy):
    """Copy from a stable tree supplied by a snapshot provider.

    The provider must either hold all writers quiesced for the context or yield
    an immutable filesystem/server snapshot. The strategy cannot enforce the
    provider's consistency guarantee itself.

    Attributes:
        provider (SourceSnapshotProvider): SourceSnapshotProvider supplying a stable tree for the full duration of
            its context.
        delegate (DirectoryCopyStrategy): Content-copy strategy retained by reference, preserving its consistency
            and callback contract.
    """

    def __init__(self, provider: SourceSnapshotProvider, delegate: DirectoryCopyStrategy | None = None):
        """Require the existing provider ABC and keep the supplied or default delegate.

        Args:
            provider (SourceSnapshotProvider): SourceSnapshotProvider supplying a stable tree for the full duration of
                its context.
            delegate (DirectoryCopyStrategy | None): Content-copy strategy retained by reference, preserving its
                consistency and callback contract.

        Returns:
            None: No return value.

        Raises:
            TypeError: An argument or mutable model field has a type rejected by this contract.
        """
        if not isinstance(provider, SourceSnapshotProvider):
            raise TypeError("provider must implement SourceSnapshotProvider.")
        self.provider = provider
        if delegate is None:
            delegate = SequentialFileCopyStrategy()
        self.delegate = delegate

    def copy_directory(
        self,
        source: Path,
        destination: Path,
        progress_callback: ProgressCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        manifest: MutableMapping[str, dict[str, str | int | None]] | None = None,
        expected_manifest: Mapping[str, dict[str, str | int | None]] | None = None,
    ) -> Path:
        """Copy from the provider using the standard metadata policy.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.
            progress_callback (ProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            manifest (MutableMapping[str, dict[str, str | int | None]] | None): Optional mutable captured-integrity
                output, replaced only on successful copy. expected_manifest can still require verification when this
                is None.
            expected_manifest (Mapping[str, dict[str, str | int | None]] | None): Previously captured integrity
                mapping to verify before publishing; None disables this comparison.

        Returns:
            Path: Final destination after successful content verification/publication. Any supplied output manifest is
                updated only on success.

        Notes:
            The provider context covers copying, any requested metadata work and the link check. Expected-manifest
            comparison and final destination publication occur afterward. The strategy cannot independently prove the
            provider's consistency guarantee.
        """
        return self._copy(source, destination, progress_callback, message_callback, manifest=manifest, expected_manifest=expected_manifest)

    def copy_directory_with_metadata(
        self,
        source: Path,
        destination: Path,
        progress_callback: ProgressCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        metadata_copier: MetadataCopier,
        manifest: MutableMapping[str, dict[str, str | int | None]] | None = None,
        expected_manifest: Mapping[str, dict[str, str | int | None]] | None = None,
    ) -> Path:
        """Apply the supplied metadata hook while the provider's source stays valid.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.
            progress_callback (ProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            metadata_copier (MetadataCopier): Optional hook receiving actual stable source and copied staging tree
                before that source context closes.
            manifest (MutableMapping[str, dict[str, str | int | None]] | None): Optional mutable captured-integrity
                output, replaced only on successful copy. expected_manifest can still require verification when this
                is None.
            expected_manifest (Mapping[str, dict[str, str | int | None]] | None): Previously captured integrity
                mapping to verify before publishing; None disables this comparison.

        Returns:
            Path: Final destination after the metadata hook completed while the actual stable source was still
                available.
        """
        return self._copy(source, destination, progress_callback, message_callback, metadata_copier=metadata_copier, manifest=manifest, expected_manifest=expected_manifest)

    def _copy(
        self,
        source: Path,
        destination: Path,
        progress_callback: CopyProgressCallback | None = None,
        message_callback: MessageCallback | None = None,
        *,
        metadata_copier: MetadataCopier | None = None,
        manifest: MutableMapping[str, dict[str, str | int | None]] | None = None,
        expected_manifest: Mapping[str, dict[str, str | int | None]] | None = None,
    ) -> Path:
        """Stage a stable-source copy, verify content and publish the completed tree.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.
            progress_callback (CopyProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            metadata_copier (MetadataCopier | None): Optional hook receiving actual stable source and copied staging
                tree before that source context closes.
            manifest (MutableMapping[str, dict[str, str | int | None]] | None): Optional mutable captured-integrity
                output, replaced only on successful copy. expected_manifest can still require verification when this
                is None.
            expected_manifest (Mapping[str, dict[str, str | int | None]] | None): Previously captured integrity
                mapping to verify before publishing; None disables this comparison.

        Returns:
            Path: Stage a stable-source copy, verify content and publish the completed tree.

        Raises:
            FileExistsError: A destination or generated staging name already exists or changes before publication.
        """
        destination = Path(destination)
        require_absent_copy_destination(destination)
        assert_no_symlinks(Path(source))
        destination.parent.mkdir(parents=True, exist_ok=True)

        # Staging is owned by this invocation; failed copies never publish a manifest.
        with tempfile.TemporaryDirectory(prefix=".provider_copy_", dir=destination.parent) as temporary_directory:
            staged = Path(temporary_directory) / "copy"
            observed: IntegrityManifest | None = {} if manifest is not None or expected_manifest is not None else None
            self._copy_stable_tree(source, staged, progress_callback, message_callback, observed, metadata_copier)
            if expected_manifest is not None:
                assert_manifest_matches(dict(expected_manifest), observed or {})
            require_absent_copy_destination(destination, after_copy=True)
            publish_staged_copy(staged, destination, manifest=manifest, observed=observed)
        return destination

    def _copy_stable_tree(
        self,
        source: Path,
        destination: Path,
        progress_callback: CopyProgressCallback | None,
        message_callback: MessageCallback | None,
        observed_manifest: MutableMapping[str, dict[str, str | int | None]] | None,
        metadata_copier: MetadataCopier | None,
    ) -> Path:
        """Complete contents and metadata before the provider releases its source.

        Args:
            source (Path): Source file or directory whose contents or metadata are read.
            destination (Path): Target path receiving the copied content or metadata.
            progress_callback (CopyProgressCallback | None): Optional observer receiving (copied_bytes, total_bytes),
                including terminal empty-tree progress; return values do not cancel copying.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.
            observed_manifest (MutableMapping[str, dict[str, str | int | None]] | None): Integrity output for this
                copy attempt, or None to preserve legacy delegates without manifest kwargs.
            metadata_copier (MetadataCopier | None): Optional hook receiving actual stable source and copied staging
                tree before that source context closes.

        Returns:
            Path: Completed staging destination after content, metadata and link checks; the provider context exits
                before control returns.

        Raises:
            NotADirectoryError: A required real directory is missing, is a link, or has another entry type.
        """
        with self.provider.create_snapshot(Path(source)) as stable_source:
            stable_source = Path(stable_source)
            if is_link_or_junction(stable_source) or not stable_source.is_dir():
                raise NotADirectoryError(f"Snapshot provider returned invalid source '{stable_source}'.")
            assert_no_symlinks(stable_source)

            copied = copy_delegate_to_stage(self.delegate, stable_source, destination, progress_callback, message_callback, manifest=observed_manifest)
            if metadata_copier is not None:
                metadata_copier(stable_source, copied)
            assert_no_symlinks(copied)
            return copied
