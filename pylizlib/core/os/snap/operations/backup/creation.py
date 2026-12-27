"""Collect snapshot backup members and publish verified archives exclusively."""

import json
import stat
import tempfile
from collections.abc import Callable, Iterator
from datetime import datetime
from functools import partial
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.archives.zip.publication import write_verified_zip_exclusive as _write_verified_zip_exclusive
from pylizlib.core.os.filesystem.tree import exclude_source_directories, is_link_or_junction
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.domain import BackupType, SnapDirAssociation, Snapshot
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.archives import SnapshotIncompleteError
from pylizlib.core.os.snap.operations.backup.names import build_backup_filename
from pylizlib.core.os.snap.storage.archives import validate_zip_archive
from pylizlib.core.os.snap.storage.archives.contents import validate_snapshot_backup
from pylizlib.core.os.snap.storage.archives.contents import verify_displaced_sources as verify_displaced_sources
from pylizlib.core.os.snap.storage.archives.manifest import BACKUP_MANIFEST_NAME, build_backup_manifest
from pylizlib.core.os.snap.storage.client_paths import mapped_paths_for
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.paths import CLIENT_PATHS_DIRECTORY, assert_no_operational_storage
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry
from pylizlib.core.os.snap.storage.transactions import recover_storage_transactions
from pylizlib.core.os.snap.storage.tree import assert_no_symlinks, iter_tree_entries_strict


class SnapshotArchiveService:
    """Build and verify ZIP backups of one stored snapshot or its live copies.

    Attributes:
        storage (SnapshotStorage): Live snapshot model, settings, captured layout and protected metadata adapter
            for this operation.
        now (Callable[[], datetime]): Zero-argument clock called once per backup to produce the existing
            filename/manifest timestamp.
    """

    def __init__(self, storage: SnapshotStorage, *, now: Callable[[], datetime] | None = None):
        """Bind the snapshot state and clock without reading or copying content.

        Args:
            storage (SnapshotStorage): Live model, layout, copy strategy and serializer.
            now (Callable[[], datetime] | None): Clock for backup timestamps, defaulting to the local clock.

        Returns:
            None: The creator retains both dependencies by reference.
        """
        self.storage = storage
        self.now = datetime.now if now is None else now

    @coordinated("storage.path_catalogue")
    def create_backup(self, backup_path: Path, prefix: str, backup_type: "BackupType", is_export: bool = False, message_callback=None) -> Path:
        """Creates, verifies and atomically publishes a zip archive of the snapshot's data.
        Failures propagate to the caller so protected operations cannot continue.

        Args:
            backup_path (Path): The directory where the backup zip file will be saved.
            prefix (str): A prefix for the backup filename.
            backup_type (BackupType): The type of backup to create (associated directories or the snapshot directory).
            is_export (bool): If True, the filename will be formatted as an export.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            Path: The path of the verified, published archive.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            SnapshotIncompleteError: If any associated source folder is missing or ceases to be readable as a
                directory during enumeration.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
            FileNotFoundError: A required source, stored association or metadata entry is absent.
        """
        result = self._create_backup(backup_path, prefix, backup_type, is_export, message_callback)
        assert result is not None
        return result

    @coordinated("storage.path_catalogue")
    def create_backup_for_existing_associations(self, backup_path: Path, prefix: str, message_callback=None) -> Path | None:
        """Back up real association destinations that currently exist, skipping absent destinations.

        Args:
            backup_path (Path): Directory receiving the completed archive.
            prefix (str): Prefix for the backup filename.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            Path | None: Published archive, or None when no association destination exists to protect.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            SnapshotIncompleteError: An existing association root is not readable as a directory.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
        """
        return self._create_backup(backup_path, prefix, BackupType.ASSOCIATED_DIRECTORIES, False, message_callback, only_existing=True)

    @coordinated("storage.path_catalogue")
    def create_backup_for_associations(
        self,
        backup_path: Path,
        prefix: str,
        associations: list[SnapDirAssociation],
        message_callback=None,
    ) -> Path:
        """Back up a caller-selected set of local roots without weakening complete AD backups.

        Args:
            backup_path (Path): Directory receiving the completed archive.
            prefix (str): Prefix for the backup filename.
            associations (list[SnapDirAssociation]): Exact roots to archive and record in the manifest.
            message_callback (MessageCallback | None): Optional status observer receiving one message string; its
                exceptions propagate according to the calling operation.

        Returns:
            Path: Published archive path after exclusive publication.

        Raises:
            SnapshotIncompleteError: A selected source root is missing or unreadable.
            ValueError: A selected source is unsafe or archive publication violates path policy.
        """
        result = self._create_backup(backup_path, prefix, BackupType.ASSOCIATED_DIRECTORIES, False, message_callback, association_subset=associations)
        assert result is not None
        return result

    @coordinated("storage.path_catalogue")
    def export_captured_associations(self, destination: Path, message_callback=None) -> Path:
        """Publish an AD export sourced from the stored association trees.

        Args:
            destination (Path): Folder receiving the completed export.
            message_callback (MessageCallback | None): Optional per-entry status observer.

        Returns:
            Path: Published archive path.
        """
        result = self._create_backup(destination, "export", BackupType.ASSOCIATED_DIRECTORIES, True, message_callback, captured=True)
        assert result is not None
        return result

    def _create_backup(
        self,
        backup_path: Path,
        prefix: str,
        backup_type: BackupType,
        is_export: bool,
        message_callback,
        *,
        only_existing: bool = False,
        association_subset: list[SnapDirAssociation] | None = None,
        captured: bool = False,
    ) -> Path | None:
        """Create and publish an archive, optionally selecting a subset of AD roots.

        Args:
            backup_path (Path): Directory receiving the completed archive and temporary manifest.
            prefix (str): Prefix included in the generated archive filename and manifest.
            backup_type (BackupType): Whether to archive associated directories or the stored snapshot directory.
            is_export (bool): Whether the archive uses the export naming convention.
            message_callback (MessageCallback | None): Optional per-entry status observer.
            only_existing (bool): Skip absent association destinations and return None when none exist.
            association_subset (list[SnapDirAssociation] | None): Exact AD roots to archive, or None to use the
                snapshot's associations.
            captured (bool): Read AD content from stored copies instead of original paths.

        Returns:
            Path | None: Published verified archive, or None when an only-existing backup has no targets.

        Raises:
            SnapshotIncompleteError: A selected association cannot be completely archived.
            OSError: Archive creation or publication fails.
            ValueError: A path, archive entry or metadata field violates backup validation.
        """
        try:
            if backup_type not in (BackupType.ASSOCIATED_DIRECTORIES, BackupType.SNAPSHOT_DIRECTORY):
                raise ValueError(f"Unsupported backup type: {backup_type}")
            recover_storage_transactions(self.storage)
            self.storage.snapshot.validate()
            self.storage.root_path()
            snapshot_json_path = self.storage.child_path(self.storage.settings.json_filename)
            manifest_snapshot = self.storage.snapshot

            # Edits may already hold the proposed model while disk still holds the old snapshot.
            if backup_type == BackupType.SNAPSHOT_DIRECTORY:
                manifest_snapshot = self.storage.metadata.from_json(snapshot_json_path)
                if manifest_snapshot.id != self.storage.snapshot.id:
                    raise ValueError("Stored snapshot ID does not match the requested backup.")
            timestamp = self.now().strftime("%Y%m%d_%H%M%S")

            associations = self.storage.snapshot.directories if backup_type == BackupType.ASSOCIATED_DIRECTORIES else None
            if association_subset is not None:
                associations = association_subset
            elif associations is not None and not captured and self.storage.settings.client_state_directory is not None:
                paths = mapped_paths_for(self.storage)
                assert paths is not None
                associations = [SnapDirAssociation(index=association.index, folder_id=association.folder_id, original_path=paths[association.folder_id].as_posix()) for association in associations]
            if only_existing:
                associations = select_existing_associations(associations or [])
                if not associations:
                    logger.info("Skipped pre-install backup snapshot=%s because no associated destination exists", self.storage.snapshot.id)
                    return None
                if len(associations) < len(self.storage.snapshot.directories):
                    logger.info(
                        "Pre-install backup will cover %s of %s associated destinations snapshot=%s",
                        len(associations),
                        len(self.storage.snapshot.directories),
                        self.storage.snapshot.id,
                    )

            base_zip_name = build_backup_filename(self.storage.snapshot.id, prefix, backup_type, timestamp, is_export)
            if backup_type == BackupType.ASSOCIATED_DIRECTORIES:
                archived_roots = [association_source(self.storage, association, captured=captured) for association in (associations or [])]
            else:
                archived_roots = [self.storage.root_path()]
            validate_archive_destination(backup_path / base_zip_name, archived_roots)

            report_phase(SnapshotOperationPhase.BACKING_UP)
            backup_path.mkdir(parents=True, exist_ok=True)

            entries = list(self._files_to_archive(backup_type, associations=associations, captured=captured))
            if any(archive_name == Path(BACKUP_MANIFEST_NAME) for _, archive_name in entries):
                raise ValueError(f"Snapshot content conflicts with reserved backup manifest '{BACKUP_MANIFEST_NAME}'.")
            manifest_path = self._write_backup_manifest(backup_path, manifest_snapshot, backup_type, prefix, is_export, timestamp, associations=associations)
            entries.append((manifest_path, Path(BACKUP_MANIFEST_NAME)))
            try:
                result = self._publish_unique_archive(backup_path, base_zip_name, entries, backup_type, message_callback)
                logger.info("Created snapshot backup snapshot=%s archive=%s type=%s", self.storage.snapshot.id, result, backup_type.name)
                return result
            finally:
                if manifest_path is not None:
                    try:
                        manifest_path.unlink(missing_ok=True)
                    except OSError as error:
                        logger.warning(f"Could not remove temporary associated-directories manifest '{manifest_path}': {error}")
        except Exception:
            logger.exception("Failed to create backup for snapshot id=%s destination=%s", self.storage.snapshot.id, backup_path)
            raise

    def _write_backup_manifest(
        self,
        directory: Path,
        snapshot: Snapshot,
        backup_type: BackupType,
        prefix: str,
        is_export: bool,
        timestamp: str,
        *,
        associations: list[SnapDirAssociation] | None = None,
    ) -> Path:
        """Write a temporary typed manifest with identity and associations for either backup type.

        Args:
            directory (Path): Existing directory receiving the temporary manifest file.
            snapshot (Snapshot): Metadata describing the snapshot version included in the archive.
            backup_type (BackupType): Whether to archive live associated directories (AD) or the stored snapshot tree
                (SD).
            prefix (str): Backup filename prefix recorded unchanged in the archive manifest.
            is_export (bool): Whether the backup uses the existing export naming convention.
            timestamp (str): Creation timestamp in YYYYMMDD_HHMMSS format using the existing naive/local naming
                convention.
            associations (list[SnapDirAssociation] | None): AD subset represented by the archive, or None to record
                every snapshot association.

        Returns:
            Path: Temporary UTF-8 JSON manifest path; the caller owns unlinking it after archive publication.
        """
        data = build_backup_manifest(snapshot, backup_type, prefix, is_export, timestamp, association_subset=associations)
        temporary_path = None
        try:
            temporary_file_context = tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=directory,
                prefix=".backup_metadata_",
                suffix=".partial",
                delete=False,
            )
            with temporary_file_context as temporary_file:
                temporary_path = Path(temporary_file.name)
                json.dump(data, temporary_file, ensure_ascii=False, indent=2)
            return temporary_path
        except Exception:
            if temporary_path is not None:
                try:
                    temporary_path.unlink(missing_ok=True)
                except OSError as error:
                    logger.warning(f"Could not remove unfinished backup manifest '{temporary_path}': {error}")
            raise

    def _files_to_archive(self, backup_type: BackupType, *, associations: list[SnapDirAssociation] | None = None, captured: bool = False) -> Iterator[tuple[Path, Path]]:
        """Enumerate the members supplied by the source rules for this archive type.

        Args:
            backup_type (BackupType): Associated-directory or snapshot-directory archive.
            associations (list[SnapDirAssociation] | None): Selected associated trees, or None for the snapshot's full list.
            captured (bool): Read associated archives from captured trees.

        Yields:
            tuple[Path, Path]: Source entry and relative member name.
        """
        if backup_type == BackupType.ASSOCIATED_DIRECTORIES:
            source_associations = self.storage.snapshot.directories if associations is None else associations
            yield from iter_associated_archive_members(self.storage, source_associations, captured=captured)
        else:
            yield from iter_snapshot_archive_members(self.storage)

    def _validate_written_archive(self, archive: Path, *, backup_type: BackupType) -> None:
        """Apply the restore member and resource checks before publication.

        Args:
            archive (Path): Completed ZIP in private staging.
            backup_type (BackupType): SD archives also verify captured content against their metadata.

        Returns:
            None: The archive passed restore preflight.
        """
        report_phase(SnapshotOperationPhase.VERIFYING)
        validate_zip_archive(
            archive,
            max_entries=self.storage.settings.max_archive_entries,
            max_uncompressed_bytes=self.storage.settings.max_archive_uncompressed_bytes,
        )
        if backup_type == BackupType.SNAPSHOT_DIRECTORY:
            validate_snapshot_backup(archive, self.storage.settings.json_filename)

    def _publish_unique_archive(self, backup_path: Path, base_zip_name: str, entries: list[tuple[Path, Path]], backup_type: BackupType, message_callback=None) -> Path:
        """Retry only final-name collisions while retaining exclusive publication.

        Args:
            backup_path (Path): Existing directory receiving the verified archive.
            base_zip_name (str): Initial filename, including the .zip suffix.
            entries (list[tuple[Path, Path]]): Fully enumerated sources and member names.
            backup_type (BackupType): Archive type used to select post-write checks.
            message_callback (Callable[[str], None] | None): Per-member observer.

        Returns:
            Path: Exclusively published archive, adding numeric suffixes on collision.

        Raises:
            OSError: If publication fails for a reason other than an existing name.
        """
        collision_index = 0
        while True:
            collision_suffix = f"_{collision_index}" if collision_index else ""
            zip_name = f"{base_zip_name[:-4]}{collision_suffix}.zip"
            zip_path = backup_path / zip_name
            if zip_path.exists() or zip_path.is_symlink():
                collision_index += 1
                continue
            try:
                return _write_verified_zip_exclusive(
                    zip_path,
                    entries,
                    message_callback,
                    compresslevel=self.storage.settings.backup_compression_level,
                    validate=partial(self._validate_written_archive, backup_type=backup_type),
                )
            except FileExistsError:
                if not (zip_path.exists() or zip_path.is_symlink()):
                    raise
                collision_index += 1


def select_existing_associations(associations: list[SnapDirAssociation]) -> list[SnapDirAssociation]:
    """Select the real local directories eligible for a partial pre-install backup.

    Args:
        associations (list[SnapDirAssociation]): Associations in snapshot order.

    Returns:
        list[SnapDirAssociation]: Present directories without linked path components, in the same order.
    """
    selected = []
    for association in associations:
        try:
            path = Path(association.original_path)
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if is_link_or_junction(path) or not stat.S_ISDIR(mode):
            continue
        assert_no_link_components(path)
        selected.append(association)
    return selected


def association_source(storage: SnapshotStorage, association: SnapDirAssociation, *, captured: bool) -> Path:
    """Resolve the tree selected for an associated-directory archive.

    Args:
        storage (SnapshotStorage): Snapshot storage for captured association trees.
        association (SnapDirAssociation): Association whose local or captured path is needed.
        captured (bool): Select the copy stored in the catalogue.

    Returns:
        Path: Root of the original or captured association tree.
    """
    return storage.child_path(association.directory_name) if captured else Path(association.original_path)


def validate_archive_destination(destination: Path, archived_roots: list[Path]) -> None:
    """Require the output ZIP to resolve outside every archived tree.

    Args:
        destination (Path): Initial archive destination before resolving name collisions.
        archived_roots (list[Path]): Trees the archive will enumerate.

    Returns:
        None: The destination resolves outside the sources.

    Raises:
        ValueError: A path cannot be resolved or the ZIP would be inside an archived tree.
    """
    try:
        resolved_destination = destination.resolve(strict=False)
        resolved_roots = [(root, root.resolve(strict=False)) for root in archived_roots]
    except Exception as error:
        raise ValueError(f"Cannot verify backup destination '{destination}': {error}") from error

    for source_root, resolved_root in resolved_roots:
        if resolved_destination.is_relative_to(resolved_root):
            raise ValueError(f"Backup destination '{destination}' is inside archived source '{source_root}'.")


def iter_associated_archive_members(storage: SnapshotStorage, associations: list[SnapDirAssociation], *, captured: bool) -> Iterator[tuple[Path, Path]]:
    """Enumerate every associated tree before yielding the first archive member.

    Args:
        storage (SnapshotStorage): Snapshot layout used for captured source paths.
        associations (list[SnapDirAssociation]): Exact roots selected for this archive.
        captured (bool): Read the captured copies from the catalogue.

    Yields:
        tuple[Path, Path]: Source entry and its relative archive name, including empty directories.

    Raises:
        SnapshotIncompleteError: A selected association is missing or ceases to be a directory.
    """
    sources = []
    missing_folders = []
    for association in associations:
        folder = association_source(storage, association, captured=captured)
        try:
            mode = folder.stat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            missing_folders.append(association.original_path)
            continue
        if not stat.S_ISDIR(mode):
            missing_folders.append(association.original_path)
            continue
        sources.append((association, folder))

    if missing_folders:
        raise SnapshotIncompleteError("Associated-directory backup", missing_folders)

    entries = []
    retained = RetainedOriginalRegistry.for_catalogue(storage.path_catalogue, storage.settings) if not captured else None
    for association, folder in sources:
        entries.append((folder, Path(association.directory_name)))
        try:
            exact_paths = () if retained is None else retained.paths_below((folder,))
            with exclude_source_directories((folder,), (), exact_paths=exact_paths):
                for tree_entry in iter_tree_entries_strict(folder):
                    entries.append((tree_entry, Path(association.directory_name) / tree_entry.relative_to(folder)))
        except (FileNotFoundError, NotADirectoryError):
            missing_folders.append(association.original_path)

    if missing_folders:
        raise SnapshotIncompleteError("Associated-directory backup", missing_folders)

    yield from entries


def iter_snapshot_archive_members(storage: SnapshotStorage) -> Iterator[tuple[Path, Path]]:
    """Enumerate a stored snapshot tree after checking its layout and links.

    Args:
        storage (SnapshotStorage): Stored tree to include in the backup.

    Yields:
        tuple[Path, Path]: Source entry and archive name relative to the snapshot root.
    """
    snapshot_root = storage.root_path()
    assert_no_symlinks(snapshot_root)
    assert_no_operational_storage(snapshot_root, allow_client_paths=True)
    for tree_entry in iter_tree_entries_strict(snapshot_root):
        relative = tree_entry.relative_to(storage.path_snapshot)
        if relative.parts[0] != CLIENT_PATHS_DIRECTORY:
            yield tree_entry, relative
