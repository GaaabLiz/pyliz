"""Prepare and publish text edits while retaining replaced files for recovery."""

import codecs
import os
import shutil
import stat
from collections.abc import Callable, Sequence
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile, mkdtemp

from pylizlib.core.data.structured_text import StructuredTextError
from pylizlib.core.data.text.encoding import EncodingDetector
from pylizlib.core.data.text.replacement import require_text_size
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.atomic import AtomicFile
from pylizlib.core.os.filesystem.durability import rename_and_sync, sync_directory
from pylizlib.core.os.filesystem.exchange import exchange_file
from pylizlib.core.os.paths.identity import same_filesystem_entry
from pylizlib.core.os.paths.safety import assert_no_link_components


@dataclass(frozen=True)
class ReplacementTarget:
    """Identity of a file and its parent as observed during confirmation.

    Attributes:
        path (Path): Destination path.
        original (os.stat_result): Original file identity and metadata.
        parent (os.stat_result): Parent directory identity.
    """

    path: Path
    original: os.stat_result
    parent: os.stat_result


@dataclass(frozen=True)
class ReplacementChange:
    """A published edit and its retained original.

    Attributes:
        path (Path): Published file.
        recovery_path (Path): Retained original file.
    """

    path: Path
    recovery_path: Path


@dataclass(frozen=True)
class PublicationIntent:
    """Filesystem identities needed to inspect an interrupted publication.

    Attributes:
        path (Path): Destination that will be exchanged.
        recovery_path (Path): Location where the replaced entry will be retained.
        staged_path (Path): Location of the replacement before exchange.
        original (os.stat_result): Original destination identity.
        staged (os.stat_result): Staged replacement identity.
        parent (os.stat_result): Destination parent identity.
    """

    path: Path
    recovery_path: Path
    staged_path: Path
    original: os.stat_result
    staged: os.stat_result
    parent: os.stat_result


@dataclass(frozen=True)
class _PreparedReplacement:
    """A staged replacement with the identity needed at publication.

    Attributes:
        path (Path): Destination file.
        temporary (Path): Staged replacement.
        original (os.stat_result): Original destination metadata.
        parent (os.stat_result): Original parent identity.
        digest (bytes): Digest of the bytes read from the original file.
    """

    path: Path
    temporary: Path
    original: os.stat_result
    parent: os.stat_result
    digest: bytes


class PublicationError(ValueError):
    """Publication encountered a conflict and retained the previous file."""

    def __init__(self, path: Path, recovery_path: Path, published: bool, cause: BaseException):
        """Describe the state of a failed publication.

        Args:
            path (Path): Destination being replaced.
            recovery_path (Path): Retained previous file.
            published (bool): Whether the replacement was already published.
            cause (BaseException): Underlying error.

        Returns:
            None: Details are exposed on the exception.
        """
        self.path = path
        self.recovery_path = recovery_path
        self.published = published
        self.cause = cause
        status = f" The replacement was already published at {path}." if published else ""
        super().__init__(f"{cause}{status} The previous file was preserved at {recovery_path}.")


class PartialReplacementError(ValueError):
    """An edit failed after the batch had already started publishing."""

    def __init__(self, path: Path, changes: Sequence[ReplacementChange], cause: BaseException):
        """Describe failed and completed destinations in a batch.

        Args:
            path (Path): Destination whose edit failed.
            changes (Sequence[ReplacementChange]): Previous successfully published edits.
            cause (BaseException): Underlying error.

        Returns:
            None: Details are exposed on the exception.
        """
        self.path = path
        self.changes = tuple(changes)
        self.cause = cause
        completed = "; ".join(str(change.path) for change in changes)
        status = f" Files already updated: {completed}" if completed else ""
        super().__init__(f"{path}: {cause}{status}")


def plan_replacement(paths: Sequence[Path]) -> tuple[ReplacementTarget, ...]:
    """Record the identities of explicit targets for a later confirmation.

    Args:
        paths (Sequence[Path]): Files selected for editing.

    Returns:
        tuple[ReplacementTarget, ...]: Identity of each selected file and parent.
    """
    targets = []
    for path in paths:
        assert_no_link_components(path)
        original = path.lstat()
        if not stat.S_ISREG(original.st_mode):
            raise StructuredTextError("The replacement target must be an existing regular file.")
        targets.append(ReplacementTarget(path, original, path.parent.stat()))
    return tuple(targets)


def replace_text_files(
    paths: Sequence[Path],
    transform: Callable[[str], str],
    *,
    max_size: int,
    recovery_prefix: str = ".pyliz-replacement-",
    protected: Sequence[Path] = (),
    confirmed_targets: Sequence[ReplacementTarget] | None = None,
    before_publish: Callable[[PublicationIntent], None] | None = None,
) -> tuple[ReplacementChange, ...]:
    """Stage every edit before publishing and retain each original file.

    Args:
        paths (Sequence[Path]): Absolute paths to existing regular files.
        transform (Callable[[str], str]): Transformation applied to each decoded file.
        max_size (int): Maximum input and encoded output size in bytes.
        recovery_prefix (str): Prefix for private sibling recovery directories.
        protected (Sequence[Path]): Entries and directories excluded from editing.
        confirmed_targets (Sequence[ReplacementTarget] | None): Expected target identities.
        before_publish (Callable[[PublicationIntent], None] | None): Called after staging and
            immediately before exchange. The caller may durably record identities or reject the
            edit. If it raises, the target remains unchanged and the staged file is cleaned up.

    Returns:
        tuple[ReplacementChange, ...]: Published changes and recovery locations.
    """
    if Path(recovery_prefix).name != recovery_prefix or "/" in recovery_prefix or "\\" in recovery_prefix:
        raise ValueError("The recovery prefix must be a single filename component.")
    confirmed = {item.path: item for item in confirmed_targets or ()}
    if confirmed_targets is not None and set(paths) != confirmed.keys():
        raise StructuredTextError("The target files changed. Review the confirmation and try again.")
    with ExitStack() as cleanup:
        prepared = []
        for path in paths:
            try:
                item = _prepare_file(path, transform, max_size, protected, cleanup, confirmed.get(path))
            except (OSError, ValueError) as error:
                if len(paths) == 1:
                    raise
                raise PartialReplacementError(path, (), error) from error
            if item is not None:
                prepared.append(item)

        _verify_prepared_files(prepared)
        return _publish_batch(prepared, len(paths), max_size, recovery_prefix, before_publish)


def _verify_prepared_files(prepared: Sequence[_PreparedReplacement]) -> None:
    """Verify all candidate identities before publishing any file.

    Args:
        prepared (Sequence[_PreparedReplacement]): Staged edits.

    Returns:
        None: All staged files are distinct, unchanged entries.
    """
    identities: dict[tuple[int, int], Path] = {}
    for item in prepared:
        identity = (item.original.st_dev, item.original.st_ino)
        if identity in identities:
            raise StructuredTextError(
                "The files {first} and {second} are linked to the same data.",
                first=str(identities[identity]),
                second=str(item.path),
            )
        identities[identity] = item.path
        _require_current_file(item.path, item.original, item.parent)


def _publish_batch(
    prepared: Sequence[_PreparedReplacement],
    target_count: int,
    max_size: int,
    recovery_prefix: str,
    before_publish: Callable[[PublicationIntent], None] | None = None,
) -> tuple[ReplacementChange, ...]:
    """Publish prepared files in order with details about any partial result.

    Args:
        prepared (Sequence[_PreparedReplacement]): Staged edits.
        target_count (int): Number of selected targets, including unchanged targets.
        max_size (int): Maximum original size used in digest verification.
        recovery_prefix (str): Prefix for sibling recovery directories.
        before_publish (Callable[[PublicationIntent], None] | None): Pre-exchange observer.

    Returns:
        tuple[ReplacementChange, ...]: Published edits.
    """
    changes = []
    for item in prepared:
        try:
            if before_publish is None:
                previous = _publish_file(item, max_size, recovery_prefix)
            else:
                previous = _publish_file(item, max_size, recovery_prefix, before_publish)
        except Exception as error:
            if target_count == 1:
                raise
            raise PartialReplacementError(item.path, changes, error) from error
        changes.append(ReplacementChange(item.path, previous))
    return tuple(changes)


def _prepare_file(
    path: Path,
    transform: Callable[[str], str],
    max_size: int,
    protected: Sequence[Path],
    cleanup: ExitStack,
    confirmed: ReplacementTarget | None,
) -> _PreparedReplacement | None:
    """Read, transform and stage one checked regular file.

    Args:
        path (Path): Target path.
        transform (Callable[[str], str]): Text transformation.
        max_size (int): Byte limit.
        protected (Sequence[Path]): Excluded entries.
        cleanup (ExitStack): Staging file cleanup.
        confirmed (ReplacementTarget | None): Expected identity.

    Returns:
        _PreparedReplacement | None: Staged edit, or None when unchanged.
    """
    if not path.is_absolute():
        raise StructuredTextError("Enter an absolute file path.")
    assert_no_link_components(path)
    resolved = path.resolve(strict=True)
    if any(same_filesystem_entry(ancestor, root) for root in protected for ancestor in (resolved, *resolved.parents)):
        raise StructuredTextError("Choose a file outside the protected paths.")
    parent = path.parent.stat()
    initial = path.lstat()
    if not stat.S_ISREG(initial.st_mode):
        raise StructuredTextError("The replacement target must be an existing regular file.")

    if confirmed is not None:
        _require_current_file(path, confirmed.original, confirmed.parent)
        initial, parent = confirmed.original, confirmed.parent

    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(AtomicFile.open_file(path, flags), "rb") as source:
        if not os.path.samestat(initial, os.fstat(source.fileno())):
            raise StructuredTextError("The target file changed during replacement.")
        original = source.read(max_size + 1)
    require_text_size(len(original), max_size)
    text, encoding, bom = _decode_text(original)
    updated = transform(text)
    require_text_size(len(updated), max_size)
    if "\x00" in updated:
        raise StructuredTextError("The replacement contains a NUL character.")
    if updated == text:
        return
    try:
        contents = bom + updated.encode(encoding)
    except UnicodeEncodeError as error:
        raise StructuredTextError("The replacement cannot be written in the file's encoding.") from error

    require_text_size(len(contents), max_size)
    with NamedTemporaryFile(dir=path.parent, delete=False) as file:
        temporary = Path(file.name)
        cleanup.callback(temporary.unlink, missing_ok=True)
        file.write(contents)
        file.flush()
        if os.name == "posix":
            staged = os.fstat(file.fileno())
            if (staged.st_uid, staged.st_gid) != (initial.st_uid, initial.st_gid):
                os.fchown(file.fileno(), initial.st_uid, initial.st_gid)
        os.fsync(file.fileno())
    shutil.copystat(path, temporary, follow_symlinks=False)
    os.utime(temporary, None)
    return _PreparedReplacement(path, temporary, initial, parent, sha256(original).digest())


def _require_current_file(path: Path, initial: os.stat_result, parent: os.stat_result) -> None:
    """Check that a destination and its parent retain their original identities.

    Args:
        path (Path): Destination path.
        initial (os.stat_result): Expected file metadata.
        parent (os.stat_result): Expected parent metadata.

    Returns:
        None: The file is unchanged.
    """
    assert_no_link_components(path)
    current = path.lstat()
    changed = "The target file changed during replacement."
    if (
        not os.path.samestat(parent, path.parent.stat())
        or not os.path.samestat(initial, current)
        or (initial.st_size, initial.st_mtime_ns, initial.st_ctime_ns) != (current.st_size, current.st_mtime_ns, current.st_ctime_ns)
    ):
        raise StructuredTextError(changed)


def _bounded_digest(path: Path, max_size: int) -> bytes:
    """Hash the original file using a bounded read.

    Args:
        path (Path): Retained original.
        max_size (int): Maximum expected file size.

    Returns:
        bytes: Digest of the bounded input.
    """
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(AtomicFile.open_file(path, flags), "rb") as source:
        return sha256(source.read(max_size + 1)).digest()


def _publish_file(item: _PreparedReplacement, max_size: int, recovery_prefix: str, before_publish: Callable[[PublicationIntent], None] | None = None) -> Path:
    """Exchange the staged file and retain the original beside the destination.

    Args:
        item (_PreparedReplacement): Staged replacement.
        max_size (int): Maximum original size.
        recovery_prefix (str): Prefix for the recovery directory.
        before_publish (Callable[[PublicationIntent], None] | None): Pre-exchange observer.

    Returns:
        Path: Path of the retained original.
    """
    path, temporary = item.path, item.temporary
    initial, parent, digest = item.original, item.parent, item.digest
    recovery = Path(mkdtemp(prefix=recovery_prefix, dir=path.parent))
    previous = recovery / path.name
    pending = temporary if os.name == "nt" else previous
    staged = temporary.stat()
    published = False
    try:
        if pending != temporary:
            rename_and_sync(temporary, pending, exclusive=True)
        _require_current_file(path, initial, parent)
        if before_publish is not None:
            before_publish(PublicationIntent(path, previous, pending, initial, staged, parent))
        _require_current_file(path, initial, parent)
        exchange_file(path, pending, previous)
        published = True
        captured = previous.lstat()
        if os.name != "nt" and not stat.S_ISREG(captured.st_mode) and os.path.samestat(staged, path.lstat()):
            logger.warning("File replacement found a different entry type; reversing the exchange")

            # A directory or link raced the final check. Return it to its original name.
            exchange_file(path, pending, previous)
            published = False
            sync_directory(path.parent)
            sync_directory(recovery)
            raise StructuredTextError("The target file changed during replacement.")
        sync_directory(path.parent)
        sync_directory(recovery)
        if not os.path.samestat(initial, captured) or captured.st_mtime_ns != initial.st_mtime_ns or captured.st_size != initial.st_size or _bounded_digest(previous, max_size) != digest:
            raise StructuredTextError("The target file changed during replacement.")
        logger.debug("File replacement committed with recovery copy retained")

        # Open handles in other applications still address this inode after the exchange.
        return previous
    except BaseException as error:
        if previous.exists() or previous.is_symlink():
            if os.path.samestat(staged, previous.lstat()):
                previous.unlink()
            else:
                if not path.exists() and not path.is_symlink():
                    try:
                        rename_and_sync(previous, path, exclusive=True)
                    except OSError:
                        pass
                    else:
                        raise error
                raise PublicationError(path, previous, published, error) from error
        raise
    finally:
        if not previous.exists() and not previous.is_symlink():
            recovery.rmdir()


def _decode_text(contents: bytes) -> tuple[str, str, bytes]:
    """Decode text while remembering the original encoding and byte order mark.

    Args:
        contents (bytes): Original file contents.

    Returns:
        tuple[str, str, bytes]: Decoded text, encoding and original BOM.
    """
    detector = EncodingDetector()
    decision = detector.detect_sample(contents)
    if decision.binary:
        raise StructuredTextError("The replacement requires a text file.")
    encoding = decision.encoding
    bom = b""
    for marker, codec in (
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
    ):
        if contents.startswith(marker):
            encoding, bom = codec, marker
            break
    try:
        text = contents[len(bom) :].decode(encoding)
    except UnicodeDecodeError as error:
        raise StructuredTextError("The file could not be decoded as text.") from error
    if "\x00" in text:
        raise StructuredTextError("The replacement requires a text file.")
    return text, encoding, bom
