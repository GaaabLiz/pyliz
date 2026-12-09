"""Public snapshot models, settings and operation results."""

import hashlib
import math
import platform
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import ClassVar, Optional

from pylizlib.core.os.snap.copy_strategy import CopyMetadataMode, DirectoryCopyStrategy, SequentialFileCopyStrategy
from pylizlib.core.os.snap.copy_strategy import ExtendedMetadataCopyStrategy as ExtendedMetadataCopyStrategy
from pylizlib.core.os.snap.copying.selection import require_copy_strategy, require_metadata_mode, strategy_after_mode_change, strategy_for_metadata_mode
from pylizlib.core.os.snap.integrity import IntegrityManifest, integrity_manifest_size_mb, validate_integrity_manifest
from pylizlib.core.os.snap.storage.archive_limits import DEFAULT_MAX_ARCHIVE_ENTRIES, DEFAULT_MAX_ARCHIVE_UNCOMPRESSED_BYTES
from pylizlib.core.os.snap.storage.original_paths import normalize_original_path


def validate_directory_component(value: str, field_name: str = "directory name", allow_empty: bool = False) -> str:
    """Validate one relative component under the snapshot library's existing rules.

    Args:
        value (str): Component to retain unchanged; separators, colon, NUL, dot/parent,
            absolute paths and an empty value are rejected unless allow_empty permits it.
        field_name (str): Human-readable field label included in validation errors.
        allow_empty (bool): Permit exactly the empty string when True, default False.

    Returns:
        str: The original accepted component, without normalization or sanitization.

    Raises:
        TypeError: If value is not a string.
        ValueError: If the component violates the rules above.

    Notes:
        This is not a complete Windows reserved-name or cross-filesystem filename validator. Whitespace is not
        stripped and names are never silently rewritten.
    """
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string.")
    if allow_empty and value == "":
        return value
    if not value or value in {".", ".."} or "/" in value or "\\" in value or ":" in value or "\x00" in value or Path(value).is_absolute() or Path(value).name != value:
        raise ValueError(f"{field_name} must be a single relative path component: {value!r}.")
    return value


@dataclass
class SnapDirAssociation:
    """Represents the association between an original directory and its copy within a snapshot.

    Attributes:
        index (int): Non-negative integer ordering label, independent of the new digest-based physical storage
            name.
        original_path (str): Rooted source spelling anchored on first initialization; link and parent components
            are not resolved, and Windows mapped drives use UNC.
        folder_id (str): Non-empty stable association identity; physical storage uses its digest, so it need not
            be a path component.
        mb_size (float | None): MiB content size (bytes / 1024**2), or None when unknown; a captured manifest is
            authoritative and construction does not scan sources.
        integrity_manifest (IntegrityManifest | None): Captured relative-path/type/size/SHA-256 mapping, or None
            for unverified legacy content.

    Notes:
        Construction anchors an initial relative source but does not recursively scan its size. Later validation
        rejects newly relative sources and can refresh a manifest-derived MiB size. New physical names depend on
        folder_id; serialized legacy storage_name values are retained by the loader and clone helper.
    """

    index: int
    original_path: str
    folder_id: str
    mb_size: float | None = None
    integrity_manifest: IntegrityManifest | None = None
    _current_index: ClassVar[int] = 0

    def __post_init__(self):
        """Validate and normalize without scanning the possibly remote source tree.

        Returns:
            None: No return value.
        """
        self._storage_name = None
        self._storage_id = None
        self._path_initialized = False
        self.validate()

    def validate(self) -> None:
        """Validate the fields that define this association's stored path.

        Returns:
            None: No return value.

        Raises:
            TypeError: An argument or mutable model field has a type rejected by this contract.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.

        Notes:
            This mutates original_path normalization and may recalculate mb_size from integrity_manifest. Relative
            source paths are accepted only during initial construction. Validation does not recursively measure or
            copy the source tree.
        """

        # Validate ordering and source identity before any path normalization.
        if type(self.index) is not int:
            raise TypeError("Snapshot directory index must be an integer.")
        if self.index < 0:
            raise ValueError("Snapshot directory index cannot be negative.")
        if not isinstance(self.original_path, str):
            raise TypeError("Snapshot directory original_path must be a string.")
        if not self.original_path or "\x00" in self.original_path:
            raise ValueError("Snapshot directory original_path must be a non-empty path without NUL characters.")
        if not isinstance(self.folder_id, str) or not self.folder_id:
            raise TypeError("Snapshot directory folder_id must be a non-empty string.")

        # Only initial construction may anchor a relative source to the current CWD.
        self.original_path = normalize_original_path(
            self.original_path,
            allow_relative=not self._path_initialized,
        )
        self._path_initialized = True

        # A supplied legacy size is accepted without scanning the source tree.
        if self.mb_size is not None:
            if type(self.mb_size) not in (int, float):
                raise TypeError("Snapshot directory mb_size must be a non-negative number or None.")
            if self.mb_size < 0 or (type(self.mb_size) is float and not math.isfinite(self.mb_size)):
                raise ValueError("Snapshot directory mb_size must be finite and non-negative.")

        # Once captured content exists, its file-byte total is authoritative.
        validate_integrity_manifest(self.integrity_manifest)

        # The captured tree is authoritative; a copied source-size estimate
        # from older metadata must not override the stored content size.
        if self.integrity_manifest is not None:
            self.mb_size = integrity_manifest_size_mb(self.integrity_manifest)

    def record_captured_content(self, manifest: IntegrityManifest) -> None:
        """Record the captured manifest and derive this association's content size.

        Args:
            manifest (IntegrityManifest): Validated content manifest produced by a completed copy.

        Returns:
            None: The manifest and its derived size are stored on this association.
        """
        validate_integrity_manifest(manifest)
        self.integrity_manifest = {path: dict(entry) for path, entry in manifest.items()}
        self.mb_size = integrity_manifest_size_mb(self.integrity_manifest)

    @classmethod
    def next_index(cls):
        """Increments and returns the class-level index for new directory associations.

        Returns:
            int: The next integer index.
        """
        cls._current_index += 1
        return cls._current_index

    @property
    def directory_name(self) -> str:
        """Return the persistent physical name for this association's stored copy.

        Returns:
            str: Persisted physical storage name when valid for the current folder_id, otherwise assoc- plus its
                SHA-256 digest. Access validates the model.

        Notes:
            Reading this property calls validate and can normalize the source or refresh its manifest-derived size.
            Persisted legacy storage names remain authoritative while their folder_id is unchanged.
        """
        self.validate()
        stored_name = getattr(self, "_storage_name", None)
        stored_id = getattr(self, "_storage_id", None)
        if stored_name is not None and stored_id == self.folder_id:
            return validate_directory_component(stored_name, "snapshot association storage name")
        digest = hashlib.sha256(self.folder_id.encode("utf-8")).hexdigest()
        return f"assoc-{digest}"

    @staticmethod
    def gen_random(source_folder_for_choices: Path, folder_id_length: int = 4) -> "SnapDirAssociation":
        """Generates a single, random SnapDirAssociation for testing purposes.

        Args:
            source_folder_for_choices (Path): A directory from which a random subfolder will be chosen.
            folder_id_length (int): The length of the random `folder_id`.

        Returns:
            SnapDirAssociation: A new `SnapDirAssociation` instance with random data.
        """
        from pylizlib.core.os.snap.models.factories import gen_random_association

        return gen_random_association(source_folder_for_choices, folder_id_length)

    @staticmethod
    def gen_random_list(count: int, source_folder_for_choices: Path) -> list["SnapDirAssociation"]:
        """Generates a list of random SnapDirAssociation objects for testing.

        Args:
            count (int): The number of associations to generate.
            source_folder_for_choices (Path): The directory from which random subfolders will be chosen.

        Returns:
            list['SnapDirAssociation']: A list of new `SnapDirAssociation` instances.
        """
        from pylizlib.core.os.snap.models.factories import gen_random_association_list

        return gen_random_association_list(count, source_folder_for_choices)

    def copy_install_to(
        self,
        catalogue_target_path: Path,
        progress_callback=None,
        message_callback=None,
        *,
        copy_strategy: DirectoryCopyStrategy | None = None,
        manifest: IntegrityManifest | None = None,
        expected_manifest: IntegrityManifest | None = None,
    ):
        """Copy this association below a storage parent using its physical directory name.

        Args:
            catalogue_target_path (Path): Parent directory receiving this association's
                directory_name; this is not the association's final directory itself.
            progress_callback (CopyProgressCallback | None): Observer receiving copied and
                total byte counts; its return value does not cancel copying.
            message_callback (MessageCallback | None): Per-file status observer.
            copy_strategy (DirectoryCopyStrategy | None): Content/consistency policy, or the
                sequential default when omitted. Legacy delegates receive four positional
                arguments when neither manifest parameter is supplied.
            manifest (IntegrityManifest | None): Mutable captured-integrity output, updated
                only after successful copy by a conforming strategy.
            expected_manifest (IntegrityManifest | None): Captured content to verify before
                success; None permits copying without this expected-content comparison.

        Returns:
            None: The legacy facade deliberately discards the strategy's Path return value.
            If either manifest input/output is provided, captured content is recorded on this
            live association after destination checks complete.

        Raises:
            TypeError: If copy_strategy does not implement the public ABC.
            ValueError: If a root/child link, containment or post-copy entry check fails.
            OSError: If copying or filesystem inspection fails; partial-copy cleanup is attempted.
            SnapshotIntegrityError: If copied content disagrees with expected_manifest.

        Notes:
            Reading directory_name validates the mutable association. Current link checks are repeated around copying;
            this API is not an atomic multi-directory transaction.
        """
        from pylizlib.core.os.snap.storage.association import copy_association

        return copy_association(self, catalogue_target_path, progress_callback, message_callback, copy_strategy=copy_strategy, manifest=manifest, expected_manifest=expected_manifest)

    @property
    def _legacy_directory_name(self) -> str:
        """Return the index-and-basename name used by snapshots before storage IDs.

        Returns:
            str: Legacy index-basename component; current normal storage names are independent of the index.

        Raises:
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
        """
        self.validate()
        basename = Path(self.original_path).name
        if not basename:
            raise ValueError("Snapshot directory original_path must have a final path component.")
        return validate_directory_component(f"{self.index}-{basename}")

    def _set_storage_name(self, storage_name: str) -> None:
        """Retain a physical name loaded from metadata or copied from a clone.

        Args:
            storage_name (str): Persisted physical association-directory component, including accepted legacy names.

        Returns:
            None: No return value.
        """
        self._storage_name = validate_directory_component(storage_name, "snapshot association storage name")
        self._storage_id = self.folder_id


class SnapEditType(Enum):
    """Supported directory-association changes: add, remove or rename by identity."""

    ADD_DIR = "Add"
    REMOVE_DIR = "Remove"
    RENAME_DIR = "Rename"


class BackupType(Enum):
    """Select live associated directories or the complete stored snapshot tree."""

    ASSOCIATED_DIRECTORIES = 1
    SNAPSHOT_DIRECTORY = 2


@dataclass
class SnapshotBackupInfo:
    """Metadata read from a backup archive, with filename fallback for legacy ZIPs.

    Attributes:
        path (Path): Archive file path retained as supplied by the caller or directory listing.
        file_name (str): Archive basename, which can differ from authoritative embedded snapshot identity.
        snapshot_id (str | None): Embedded snapshot ID or legacy filename hint; None when identity cannot be
            recognized.
        backup_type (BackupType | None): Associated-directory or stored-snapshot archive type; None when not
            recognized.
        prefix (str): Prefix recorded in the manifest or inferred from the legacy filename; empty when unknown.
        created_at (datetime | None): Naive parsed backup timestamp, or None when unavailable; no timezone is
            inferred.
        is_export (bool): Whether manifest/filename identifies an export; unknown fallback entries use False.

    """

    path: Path
    file_name: str
    snapshot_id: str | None
    backup_type: BackupType | None
    prefix: str
    created_at: datetime | None
    is_export: bool


@dataclass(frozen=True)
class SnapshotRestoreTarget:
    """One validated destination and its identity at the time of confirmation.

    An absent identity means the restore will create the destination. For a
    local folder the original path and folder ID come from the archive.

    Attributes:
        path (Path): Destination path to inspect.
        identity (tuple[int, ...] | None): Filesystem identity observed during preview.
        original_path (str | None): Recorded local source path.
        folder_id (str | None): Stable local association ID.
    """

    path: Path
    identity: tuple[int, ...] | None
    original_path: str | None = None
    folder_id: str | None = None

    @property
    def replaces_existing(self) -> bool:
        """Return whether the destination already existed during planning.

        Returns:
            bool: Whether the destination existed during preview.
        """
        return self.identity is not None


@dataclass(frozen=True)
class SnapshotRestorePlan:
    """Archive identity, stored version and exact targets for a confirmed restore.

    Pass the complete plan back to the catalogue to revalidate it before
    replacing any target. An alternative directory is used only for local
    folders. Its destination subdirectories must be absent.

    Attributes:
        catalogue_path (Path): Catalogue selected for restore.
        archive_path (Path): Path to the backup ZIP.
        archive_identity (tuple[int, ...]): Observed archive file identity.
        backup_type (BackupType): Contents represented by the archive.
        snapshot_id (str): Snapshot identity recorded by the archive.
        archive_created_at (datetime | None): Creation timestamp recorded by the archive.
        snapshot_name (str | None): Stored snapshot name, when available.
        snapshot_version (str | None): Stored snapshot timestamp, when available.
        targets (tuple[SnapshotRestoreTarget, ...]): Exact destinations proposed for restore.
        alternative_directory (Path | None): Existing parent for alternative recovery destinations.
        backup_directory (Path | None): Configured backup directory during preview.
    """

    catalogue_path: Path
    archive_path: Path
    archive_identity: tuple[int, ...]
    backup_type: BackupType
    snapshot_id: str
    archive_created_at: datetime | None
    snapshot_name: str | None
    snapshot_version: str | None
    targets: tuple[SnapshotRestoreTarget, ...]
    alternative_directory: Path | None
    backup_directory: Path | None


@dataclass(frozen=True)
class SnapshotBackupCleanupPlan:
    """Capture exactly which managed backup files the caller may confirm.

    Attributes:
        catalogue_path (Path): Catalogue used to prepare the cleanup.
        directory (Path | None): Resolved configured backup directory.
        archives (tuple[tuple[Path, tuple[int, ...]], ...]): Archive paths and their observed file identities.
    """

    catalogue_path: Path
    directory: Path | None
    archives: tuple[tuple[Path, tuple[int, ...]], ...]

    @property
    def paths(self) -> tuple[Path, ...]:
        """Return the files to display in the cleanup confirmation.

        Returns:
            tuple[Path, ...]: Exact archive paths awaiting confirmation.
        """
        return tuple(path for path, _ in self.archives)


@dataclass(frozen=True)
class SnapshotCatalogueView:
    """Data loaded together for a catalogue overview.

    Attributes:
        snapshots (list[Snapshot]): Current published snapshots.
        statistics (SnapshotCatalogueStatistics | None): Summary when available.
        unreadable_snapshots (tuple[tuple[Path, str], ...]): Skipped catalogue paths and their read errors.
        backups (list[SnapshotBackupInfo] | None): Backup listing when available.
    """

    snapshots: list["Snapshot"]
    statistics: "SnapshotCatalogueStatistics | None"
    backups: list[SnapshotBackupInfo] | None
    unreadable_snapshots: tuple[tuple[Path, str], ...] = ()

    @property
    def backup_count(self) -> int | None:
        """Count identified automatic backups from the loaded listing.

        Returns:
            int | None: Number of identified backups, or None when listing failed.
        """
        if self.backups is None:
            return None
        return sum(
            1
            for backup in self.backups
            if not backup.is_export and backup.backup_type in (BackupType.ASSOCIATED_DIRECTORIES, BackupType.SNAPSHOT_DIRECTORY) and backup.created_at is not None and bool(backup.snapshot_id)
        )


class SnapshotDiffStatus(str, Enum):
    """Outcome or availability of a file’s textual comparison."""

    TEXT = "text"
    BINARY = "binary"
    TOO_LARGE = "too_large"
    BUDGET_EXHAUSTED = "budget_exhausted"
    ENCODING_ONLY = "encoding_only"
    UNCHANGED = "unchanged"
    NOT_REQUESTED = "not_requested"


@dataclass(frozen=True)
class SnapshotComparedFile:
    """A file found on just one side of the comparison.

    Attributes:
        relative_path (str): POSIX path relative to the associated directory.
        size_bytes (int): Size of the version that exists.
    """

    relative_path: str
    size_bytes: int


@dataclass(frozen=True)
class SnapshotModifiedFile:
    """Two versions at the same relative path with different file contents.

    Attributes:
        relative_path (str): POSIX path relative to the associated directory.
        snapshot_size_bytes (int): Size of the archived version.
        local_size_bytes (int): Size of the current local version.
        diff_status (SnapshotDiffStatus): Whether the preview is available and why it may be absent.
        text_diff (str | None): Ready-to-display unified diff, archived to local, when available.
    """

    relative_path: str
    snapshot_size_bytes: int
    local_size_bytes: int
    diff_status: SnapshotDiffStatus
    text_diff: str | None = None


@dataclass(frozen=True)
class SnapshotTextDiffRow:
    """One aligned row for side-by-side file comparison.

    Attributes:
        snapshot_line (str | None): Archived text without its line ending, or None for a gap.
        local_line (str | None): Current text without its line ending, or None for a gap.
        changed (bool): Whether the row belongs to an insertion, deletion or replacement.
    """

    snapshot_line: str | None
    local_line: str | None
    changed: bool


@dataclass(frozen=True)
class SnapshotFileComparison:
    """Detailed comparison of two current versions of the same relative file.

    Attributes:
        relative_path (str): POSIX path relative to the associated folder.
        status (SnapshotDiffStatus): Whether the versions can be displayed as a text difference.
        rows (tuple[SnapshotTextDiffRow, ...]): All aligned lines when status is TEXT.
    """

    relative_path: str
    status: SnapshotDiffStatus
    rows: tuple[SnapshotTextDiffRow, ...] = ()


@dataclass(frozen=True)
class SnapshotAssociationComparison:
    """File changes within one captured folder compared with its original path.

    Attributes:
        folder_id (str): Stable identifier of the association.
        local_path (Path): Original folder selected by the snapshot.
        added (tuple[SnapshotComparedFile, ...]): Files only in the local folder.
        modified (tuple[SnapshotModifiedFile, ...]): Files with different bytes at the same path.
        removed (tuple[SnapshotComparedFile, ...]): Files only in the captured folder.
        error (str | None): Scan failure. If present, there are no change claims for this folder.
    """

    folder_id: str
    local_path: Path
    added: tuple[SnapshotComparedFile, ...] = ()
    modified: tuple[SnapshotModifiedFile, ...] = ()
    removed: tuple[SnapshotComparedFile, ...] = ()
    error: str | None = None


@dataclass(frozen=True)
class SnapshotComparisonReport:
    """Results in snapshot association order, including inaccessible folders.

    Attributes:
        snapshot_id (str): Identifier of the persisted snapshot that was compared.
        snapshot_name (str): Display name of that snapshot.
        associations (tuple[SnapshotAssociationComparison, ...]): Per-folder changes or scan errors.
    """

    snapshot_id: str
    snapshot_name: str
    associations: tuple[SnapshotAssociationComparison, ...]


@dataclass(frozen=True)
class SnapshotInstallationPlan:
    """Describe one snapshot's destinations and requested installation mode.

    Attributes:
        catalogue_path (Path): Catalogue used to read the plan.
        snapshot_id (str): Snapshot selected by the caller.
        associations (tuple[tuple[str, Path], ...]): Association IDs and destinations in order.
        clear_destination (bool): Replace entire roots when True, or merge when False.
        revision (str | None): SHA-256 of the snapshot metadata confirmed with these paths, when client mappings apply.
    """

    catalogue_path: Path
    snapshot_id: str
    associations: tuple[tuple[str, Path], ...]
    clear_destination: bool
    revision: str | None = None

    @property
    def paths(self) -> list[Path]:
        """List target paths in association order.

        Returns:
            list[Path]: Paths to show for confirmation.
        """
        return [path for _, path in self.associations]


@dataclass(frozen=True)
class SnapshotOperationResult:
    """Report the automatic backup produced by a successful catalogue operation.

    Attributes:
        backup_path (Path | None): Published archive path, or None when no automatic backup was created.
    """

    backup_path: Path | None


@dataclass(frozen=True)
class SnapshotSyncResult(SnapshotOperationResult):
    """Report archives created before a local update.

    Attributes:
        backup_path (Path | None): Archive of the stored snapshot version.
        local_backup_path (Path | None): Archive of existing live association folders.
    """

    local_backup_path: Path | None = None


@dataclass(frozen=True)
class SnapshotUpdateResult(SnapshotOperationResult):
    """Report a saved snapshot update and its automatic backup.

    Attributes:
        snapshot (Snapshot): Saved model after applying the edit.
    """

    snapshot: "Snapshot"


@dataclass(frozen=True)
class SnapshotCatalogueImportReport:
    """Report outcomes of the individual directories in a catalogue archive.

    Attributes:
        imported (list[str]): IDs of the snapshots published by this import.
        skipped (list[str]): IDs left in place because they already existed.
        failed (dict[str, str]): Archive directory names and their failure reasons.
    """

    imported: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class SnapshotFileInfo:
    """Identify a file within a captured association.

    Attributes:
        snapshot_id (str): ID of the snapshot containing the file.
        folder_id (str): Persistent ID of the association containing the file.
        relative_path (str): POSIX path relative to the association root.
        size_bytes (int): Logical file size in bytes.
    """

    snapshot_id: str
    folder_id: str
    relative_path: str
    size_bytes: int


@dataclass(frozen=True)
class SnapshotCatalogueStatistics:
    """Counts and logical sizes for the published contents of a snapshot catalogue.

    Attributes:
        catalogue_path (Path): Catalogue root supplied to the query.
        snapshot_count (int): Number of published snapshots with valid metadata.
        total_size_bytes (int): Sum of captured file sizes in bytes, counting each stored path.
        file_count (int): Number of captured file paths across all snapshots.
        directory_count (int): Number of captured directories, including each association root and empty folders.
        largest_file (SnapshotFileInfo | None): Largest captured file, or None when there are no files. Ties use
            the lexicographically greatest snapshot ID, folder ID, then relative path.
        oldest_snapshot_date (datetime | None): Earliest recorded creation datetime, or None for an empty catalogue.
        newest_snapshot_date (datetime | None): Latest recorded creation datetime, or None for an empty catalogue.
        backup_count (int | None): Recognized ZIP archives in the configured backup directory, or None if skipped.
    """

    catalogue_path: Path
    snapshot_count: int
    total_size_bytes: int
    file_count: int
    directory_count: int
    largest_file: SnapshotFileInfo | None
    oldest_snapshot_date: datetime | None
    newest_snapshot_date: datetime | None
    backup_count: int | None

    @property
    def average_snapshot_size_bytes(self) -> float:
        """Return the mean logical size across all snapshots.

        Returns:
            float: Total bytes divided by the snapshot count, or 0.0 for an empty catalogue.
        """
        return self.total_size_bytes / self.snapshot_count if self.snapshot_count else 0.0


class SnapshotSortKey(Enum):
    """Snapshot attribute names accepted by the stable sorting helper."""

    ID = "id"
    NAME = "name"
    DESCRIPTION = "desc"
    AUTHOR = "author"
    DATE_CREATED = "date_created"
    DATE_MODIFIED = "date_modified"
    DATE_LAST_USED = "date_last_used"
    DATE_LAST_MODIFIED = "date_last_modified"
    ASSOC_DIR_MB_SIZE = "get_assoc_dir_mb_size"


@dataclass
class SnapEditAction:
    """Represents a single atomic change (addition, removal or rename of a directory)
    to a snapshot's structure.

    Attributes:
        action_type (SnapEditType): The type of edit (ADD_DIR, REMOVE_DIR or RENAME_DIR).
        timestamp (datetime): The time the action was created.
        new_path (str): The path of the directory being added (for ADD_DIR actions).
        folder_id_to_remove (str): The ID of the folder to remove (for REMOVE_DIR actions).
        directory_name_to_remove (str): The name of the directory to remove (for REMOVE_DIR actions).
        old_directory_name (str): Legacy stored source component for rename/removal identity resolution.
        new_directory_name (str): Legacy requested physical rename target component.
        folder_id (str): Non-empty stable association identity; physical storage uses its digest, so it need not
            be a path component.

    Notes:
        Construction validates field types and normalizes a non-empty ADD_DIR source. It does not establish that
        actions match stored metadata: the edit planner later resolves stable IDs and legacy names and rejects
        ambiguity.
    """

    action_type: SnapEditType
    timestamp: datetime = field(default_factory=datetime.now)
    new_path: str = ""
    folder_id_to_remove: str = ""
    directory_name_to_remove: str = ""
    old_directory_name: str = ""
    new_directory_name: str = ""
    folder_id: str = ""

    def __post_init__(self):
        """Validate a newly constructed edit before it can be used in a filesystem plan.

        Returns:
            None: No return value.
        """
        self._path_initialized = False
        self.validate()

    def validate(self) -> None:
        """Validate every action field before it can participate in a filesystem plan.

        Returns:
            None: No return value.

        Raises:
            TypeError: An argument or mutable model field has a type rejected by this contract.
        """
        if not isinstance(self.action_type, SnapEditType):
            raise TypeError("Snapshot edit action_type must be a SnapEditType.")
        if not isinstance(self.timestamp, datetime):
            raise TypeError("Snapshot edit timestamp must be a datetime.")
        for name in ("new_path", "folder_id_to_remove", "folder_id"):
            value = getattr(self, name)
            if not isinstance(value, str):
                raise TypeError(f"Snapshot edit {name} must be a string.")
        if self.action_type == SnapEditType.ADD_DIR and self.new_path:
            self.new_path = normalize_original_path(
                self.new_path,
                allow_relative=not self._path_initialized,
            )
        self._path_initialized = True
        for name in ("directory_name_to_remove", "old_directory_name", "new_directory_name"):
            validate_directory_component(getattr(self, name), name, allow_empty=True)


@dataclass
class SnapshotSettings:
    """Holds configuration settings for snapshot management.

    Attributes:
        json_filename (str): The name of the snapshot metadata file.
        backup_path (Path | None): The directory to store backups.
        backup_pre_install (bool): Whether to create a backup before installing a snapshot.
        backup_pre_modify (bool): Whether to create a backup before modifying a snapshot.
        backup_pre_delete (bool): Whether to create a backup before deleting a snapshot.
        backup_delete_to_trash (bool): Whether deleted backup archives are moved to the system Trash.
        install_with_everyone_full_control (bool): If on Windows, whether to grant 'Everyone' full control over
            installed directories (default False).
        snap_id_length (int): The character length for new snapshot IDs.
        folder_id_length (int): The character length for new folder association IDs.
        copy_strategy (DirectoryCopyStrategy): Live content-copy strategy; assigning it under EXTENDED mode adds
            one metadata wrapper when needed.
        allow_unverified_legacy_snapshots (bool): Permit installing legacy associations without an integrity
            manifest and migrate older metadata during archive import when True; False by default.
        copy_metadata_mode (CopyMetadataMode): BASIC or EXTENDED metadata selection; assigning it can wrap or
            unwrap copy_strategy.
        archive_temp_directory (Path | None): Optional ZIP extraction parent. None uses catalogue storage for
            SD/imports or a selected AD destination volume.
        local_source_excluded_directory_prefixes (tuple[str, ...]): Directory-name prefixes omitted when acquiring
            live association sources. Rollback and removal backups are unaffected.
        max_archive_uncompressed_bytes (int | None): Maximum declared expanded ZIP bytes, default 100 * 1024**3;
            None disables the bound.
        max_archive_entries (int | None): Maximum ZIP members including directories/manifests, default 1000000;
            None disables the bound.
        backup_compression_level (int): DEFLATE compression level from 0 to 9, default 6.
        client_state_directory (Path | None): Client-private directory for installation state.
            Supply a local, per-user directory when opening a shared catalogue.

    Notes:
        This is mutable live configuration. Changing metadata mode can replace copy_strategy with a wrapper or its
        original delegate. Backup-before flags take effect only when backup_path is configured. Backup deletion uses
        the system Trash only when backup_delete_to_trash is True; its default preserves permanent deletion. Public
        manager/catalogue constructors retain their historical shared default settings objects unless a fresh
        settings instance is supplied.
    """

    json_filename: str = "snapshot.json"
    backup_path: Path | None = None
    backup_pre_install: bool = False
    backup_pre_modify: bool = False
    backup_pre_delete: bool = False
    backup_delete_to_trash: bool = False
    install_with_everyone_full_control: bool = False
    snap_id_length: int = 20
    folder_id_length: int = 6
    copy_strategy: DirectoryCopyStrategy = field(default_factory=SequentialFileCopyStrategy)
    allow_unverified_legacy_snapshots: bool = False
    copy_metadata_mode: CopyMetadataMode = CopyMetadataMode.BASIC
    local_source_excluded_directory_prefixes: tuple[str, ...] = ()
    archive_temp_directory: Path | None = None
    max_archive_uncompressed_bytes: int | None = DEFAULT_MAX_ARCHIVE_UNCOMPRESSED_BYTES
    max_archive_entries: int | None = DEFAULT_MAX_ARCHIVE_ENTRIES
    backup_compression_level: int = 6
    client_state_directory: Path | None = None

    def __setattr__(self, name, value):
        """Assign a setting while keeping copy strategy and metadata mode synchronized.

        Args:
            name (str): Setting attribute being assigned.
            value (object): New value, validated when assigning strategy or mode.

        Returns:
            None: The setting is assigned after any required strategy wrapping.

        Raises:
            TypeError: If a strategy, metadata mode, or compression level has an invalid type.
            ValueError: If a compression level is outside the supported range.

        Notes:
            Switching away from EXTENDED unwraps its delegate. Assigning an explicit extended strategy while BASIC is
            already selected retains that strategy.
        """
        if name == "copy_strategy":
            value = self._copy_strategy_for_assignment(value)
        elif name == "copy_metadata_mode":
            self._update_strategy_for_mode(value)
        elif name == "backup_compression_level":
            if type(value) is not int:
                raise TypeError("backup_compression_level must be an integer from 0 to 9.")
            if not 0 <= value <= 9:
                raise ValueError("backup_compression_level must be between 0 and 9.")
        object.__setattr__(self, name, value)

    def _copy_strategy_for_assignment(self, value: object) -> DirectoryCopyStrategy:
        """Validate a strategy and add only the wrapper required by the current mode.

        Args:
            value (object): Strategy supplied during construction or later mutation.

        Returns:
            DirectoryCopyStrategy: The same strategy, or one extended-metadata wrapper around it. Already-extended
                strategies are never wrapped a second time.

        Raises:
            TypeError: If value does not implement the public strategy ABC.
        """
        strategy = require_copy_strategy(value)
        mode = self.__dict__.get("copy_metadata_mode", CopyMetadataMode.BASIC)
        return strategy_for_metadata_mode(strategy, mode)

    def _update_strategy_for_mode(self, value: object) -> None:
        """Adjust the strategy before the new metadata mode itself is assigned.

        Args:
            value (object): Proposed CopyMetadataMode, validated before any mutation.

        Returns:
            None: The strategy is wrapped/unwrapped only for the existing mode rules; the caller remains responsible
                for assigning copy_metadata_mode afterward.

        Raises:
            TypeError: If value is not a CopyMetadataMode.
        """
        mode = require_metadata_mode(value)
        previous_mode = self.__dict__.get("copy_metadata_mode")
        strategy = self.__dict__.get("copy_strategy")
        selected = strategy_after_mode_change(strategy, previous_mode, mode)
        if selected is not strategy:
            object.__setattr__(self, "copy_strategy", selected)

    def __post_init__(self):
        """Validate copy configuration and the legacy-install flag.

        Returns:
            None: No return value.

        Raises:
            TypeError: An argument or mutable model field has a type rejected by this contract.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.

        Notes:
            The generated dataclass constructor already passes strategy/mode assignments through __setattr__.
            Construction and later mutations therefore use the same wrapper policy.
        """
        require_copy_strategy(self.copy_strategy)
        if type(self.backup_delete_to_trash) is not bool:
            raise TypeError("backup_delete_to_trash must be a boolean.")
        if type(self.allow_unverified_legacy_snapshots) is not bool:
            raise TypeError("allow_unverified_legacy_snapshots must be a boolean.")
        require_metadata_mode(self.copy_metadata_mode)
        if self.archive_temp_directory is not None and not isinstance(self.archive_temp_directory, Path):
            raise TypeError("archive_temp_directory must be a pathlib.Path or None.")
        for name in ("max_archive_uncompressed_bytes", "max_archive_entries"):
            limit = getattr(self, name)
            if limit is not None and type(limit) is not int:
                raise TypeError(f"{name} must be a non-negative integer or None.")
            if limit is not None and limit < 0:
                raise ValueError(f"{name} cannot be negative.")

    @property
    def bck_before_install_enabled(self) -> bool:
        """Checks if backup before installation is enabled and a path is set.

        Returns:
            bool: True only when backup_pre_install is enabled and backup_path is configured.
        """
        return self.backup_pre_install and self.backup_path is not None

    @property
    def bck_before_modify_enabled(self) -> bool:
        """Checks if backup before modification is enabled and a path is set.

        Returns:
            bool: True only when backup_pre_modify is enabled and backup_path is configured.
        """
        return self.backup_pre_modify and self.backup_path is not None

    @property
    def bck_before_delete_enabled(self) -> bool:
        """Checks if backup before deletion is enabled and a path is set.

        Returns:
            bool: True only when backup_pre_delete is enabled and backup_path is configured.
        """
        return self.backup_pre_delete and self.backup_path is not None


@dataclass
class Snapshot:
    """Represents a snapshot, which is a collection of directory associations
    and metadata at a specific point in time.

    Attributes:
        id (str): Non-empty snapshot ID used as one catalogue component under the library's existing component
            rules.
        name (str): Display name; it does not determine the stored directory component.
        desc (str): A description of the snapshot's purpose or contents.
        author (str): The user who created the snapshot.
        directories (list[SnapDirAssociation]): A list of `SnapDirAssociation` objects linking to the original
            directories.
        tags (list[str]): A list of strings for categorizing the snapshot.
        date_created (datetime): Creation datetime; the default is local naive datetime.now(), while supplied
            datetimes retain their timezone.
        date_modified (datetime | None): Last catalogue edit datetime or None; existing local/naive-compatible
            handling is retained.
        date_last_used (datetime | None): Last installed-use datetime or None; post-commit metadata errors expose
            whether its new value was published.
        date_last_modified (datetime | None): Last source synchronization datetime or None; library
            synchronization uses local datetime.now().
        os_created (str): Originating platform.system() label used to reject incompatible destructive operations.
        data (dict[str, str]): A dictionary for storing custom, arbitrary key-value data.
        capture_started_at (datetime | None): Timezone-aware acquisition start or None; library acquisitions use
            UTC.
        capture_completed_at (datetime | None): Timezone-aware acquisition completion or None; when both endpoints
            exist, completion cannot precede start.

    Notes:
        Construction validates contained associations and their path normalization. The model remains mutable and
        filesystem operations revalidate it. Association IDs and physical storage names must be unique; tags and
        custom data are strings. Capture endpoints must be timezone-aware, while other dates retain legacy
        datetime handling.
    """

    id: str
    name: str
    desc: str
    author: str = field(default="UnknownUser")
    directories: list[SnapDirAssociation] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    date_created: datetime = field(default_factory=datetime.now)
    date_modified: datetime | None = None
    date_last_used: datetime | None = None
    date_last_modified: datetime | None = None
    os_created: str = field(default_factory=platform.system)
    data: dict[str, str] = field(default_factory=dict)
    capture_started_at: datetime | None = None
    capture_completed_at: datetime | None = None

    def __post_init__(self):
        """Validate a new mutable snapshot and every contained association.

        Returns:
            None: No return value.
        """
        self.validate()

    def validate(self) -> None:
        """Validate snapshot metadata, including every association used for paths.

        Returns:
            None: No return value.

        Raises:
            TypeError: An argument or mutable model field has a type rejected by this contract.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
        """

        # Check textual identity before it can influence any stored path.
        for name in ("id", "name", "desc", "author", "os_created"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"Snapshot {name} must be a string.")
        if not self.id:
            raise ValueError("Snapshot ID cannot be empty.")
        validate_directory_component(self.id, "Snapshot ID")

        self._validate_dates()
        self._validate_associations()

        if not isinstance(self.tags, list) or any(not isinstance(tag, str) for tag in self.tags):
            raise TypeError("Snapshot tags must be a list of strings.")
        if not isinstance(self.data, dict) or any(not isinstance(key, str) or not isinstance(value, str) for key, value in self.data.items()):
            raise TypeError("Snapshot data must be a dictionary of strings.")

    @property
    def tags_as_string(self) -> str:
        """Returns the list of tags as a single, comma-separated string.

        Returns:
            str: Sorted tags joined by comma-space, or one space when tags is empty.
        """
        return ", ".join(sorted(self.tags)) if self.tags else " "

    def get_for_table_array(self, key_list: list[str]) -> list[str]:
        """Generates a list of strings representing the snapshot's data for table display.

        Args:
            key_list (list[str]): A list of keys to retrieve from the snapshot's data dictionary.

        Returns:
            list[str]: Name, description, requested data values, date_created formatted as DD/MM/YYYY HH:MM:SS, and tags_as_string, in that order.
        """
        array = [self.name, self.desc]
        for key in key_list:
            value = self.data.get(key, "")
            array.append(value)
        array.append(self.date_created.strftime("%d/%m/%Y %H:%M:%S"))
        array.append(self.tags_as_string)
        return array

    @property
    def folder_name(self) -> str:
        """The name of the snapshot's folder in the catalogue, which is its ID.

        Returns:
            str: Snapshot ID used as its catalogue-directory component.
        """
        return self.id

    @property
    def get_assoc_dir_mb_size(self) -> float:
        """Returns the sum of the mb_size of all associated directories.

        Returns:
            float: Sum of known captured association sizes in MiB; unknown values are omitted and an empty sum is
                zero.
        """
        return sum(d.mb_size for d in self.directories if d.mb_size is not None)

    def add_data_item(self, key: str, value: str) -> None:
        """Adds a key-value pair to the custom data dictionary.

        Args:
            key (str): The key for the data item.
            value (str): The value to store.

        Returns:
            None: No return value.
        """
        self.data[key] = value

    def remove_data_item(self, key: str) -> Optional[str]:
        """Removes an item from the data dictionary and returns its value.

        Args:
            key (str): The key of the item to remove.

        Returns:
            Optional[str]: The value of the removed item, or None if the key was not found.
        """
        return self.data.pop(key, None)

    def has_data_item(self, key: str) -> bool:
        """Checks if a key exists in the data dictionary.

        Args:
            key (str): The key to check.

        Returns:
            bool: True if the key exists, False otherwise.
        """
        return key in self.data

    def get_data_item(self, key: str, default: str = "") -> str:
        """Gets a value from the data dictionary, returning a default if the key is not found.

        Args:
            key (str): The key of the item to retrieve.
            default (str): The default value to return if the key is not found.

        Returns:
            str: The value associated with the key, or the default value.
        """
        return self.data.get(key, default)

    def clear_all_data(self) -> None:
        """Clears all items from the data dictionary.

        Returns:
            None: No return value.
        """
        self.data.clear()

    def edit_data_item(self, key: str, new_value: str) -> None:
        """Edits the value of an existing item in the data dictionary.

        Args:
            key (str): The key of the item to edit.
            new_value (str): The new value to set.

        Returns:
            None: No return value.

        Raises:
            KeyError: If the key does not exist in the data dictionary.
        """
        if key in self.data:
            self.data[key] = new_value
        else:
            raise KeyError(f"Key '{key}' not found in data.")

    def clone(self) -> "Snapshot":
        """Creates a deep, independent copy of the Snapshot instance.

        Returns:
            Snapshot: A new `Snapshot` object with the same data as the original.
        """
        return Snapshot(
            id=self.id,
            name=self.name,
            desc=self.desc,
            author=self.author,
            directories=[self._clone_association(dir_assoc) for dir_assoc in self.directories],
            tags=list(self.tags),
            date_created=self.date_created,
            date_modified=self.date_modified,
            date_last_used=self.date_last_used,
            date_last_modified=self.date_last_modified,
            os_created=self.os_created,
            data=dict(self.data),
            capture_started_at=self.capture_started_at,
            capture_completed_at=self.capture_completed_at,
        )

    def _validate_dates(self) -> None:
        """Validate legacy dates and the timezone-aware capture interval.

        Returns:
            None: Every supplied date is valid and the capture interval is ordered.

        Raises:
            TypeError: A date has a type other than datetime or an accepted None.
            ValueError: A capture timestamp lacks a timezone or the interval is reversed.
        """
        if not isinstance(self.date_created, datetime):
            raise TypeError("Snapshot date_created must be a datetime.")
        for name in ("date_modified", "date_last_used", "date_last_modified"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, datetime):
                raise TypeError(f"Snapshot {name} must be a datetime or None.")
        for name in ("capture_started_at", "capture_completed_at"):
            value = getattr(self, name)
            if value is not None and not isinstance(value, datetime):
                raise TypeError(f"Snapshot {name} must be a timezone-aware datetime or None.")
            if value is not None and (value.tzinfo is None or value.utcoffset() is None):
                raise ValueError(f"Snapshot {name} must include an explicit timezone.")
        if self.capture_started_at is not None and self.capture_completed_at is not None:
            if self.capture_completed_at < self.capture_started_at:
                raise ValueError("Snapshot capture_completed_at cannot precede capture_started_at.")

    def _validate_associations(self) -> None:
        """Validate association models and require unique names and IDs.

        Returns:
            None: All associations are valid and unique within the snapshot.

        Raises:
            TypeError: The directories field is not a list of association models.
            ValueError: Two associations share a stored name or a folder ID.
        """
        if not isinstance(self.directories, list) or any(not isinstance(item, SnapDirAssociation) for item in self.directories):
            raise TypeError("Snapshot directories must be a list of SnapDirAssociation objects.")
        for association in self.directories:
            association.validate()
        directory_names = [association.directory_name for association in self.directories]
        folder_ids = [association.folder_id for association in self.directories]
        if len(set(directory_names)) != len(directory_names):
            raise ValueError("Snapshot association directory names must be unique.")
        if len(set(folder_ids)) != len(folder_ids):
            raise ValueError("Snapshot association folder IDs must be unique.")

    @staticmethod
    def _clone_association(dir_assoc: SnapDirAssociation) -> SnapDirAssociation:
        """Clone all association metadata while retaining its stable storage path.

        Args:
            dir_assoc (SnapDirAssociation): Directory association whose stored contents or installed copy is operated
                on.

        Returns:
            SnapDirAssociation: Independent association metadata retaining the same stable physical storage name.
        """
        clone = SnapDirAssociation(
            index=dir_assoc.index,
            original_path=dir_assoc.original_path,
            folder_id=dir_assoc.folder_id,
            mb_size=dir_assoc.mb_size,
            integrity_manifest=({path: dict(entry) for path, entry in dir_assoc.integrity_manifest.items()} if dir_assoc.integrity_manifest is not None else None),
        )
        clone._set_storage_name(dir_assoc.directory_name)
        return clone
