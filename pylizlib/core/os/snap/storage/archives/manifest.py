"""Versioned metadata stored inside snapshot backup ZIP archives."""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PureWindowsPath

from pylizlib.core.os.snap.domain import BackupType, SnapDirAssociation, Snapshot, validate_directory_component

BACKUP_MANIFEST_NAME = ".pyliz_backup_manifest.json"
BACKUP_MANIFEST_FORMAT = "pyliz-snapshot-backup"
BACKUP_MANIFEST_VERSION = 1
LEGACY_ASSOCIATED_DIRECTORIES_MANIFEST = ".pyliz_ad_manifest.json"
LEGACY_ASSOCIATED_DIRECTORIES_MANIFEST_FORMAT = "pyliz-associated-directories"


@dataclass(frozen=True)
class ArchivedAssociation:
    """Association identity and origin path captured when an archive is made.

    Attributes:
        folder_id (str): Non-empty stable association identity; physical storage uses its digest, so it need not
            be a path component.
        index (int): Non-negative integer ordering label, independent of the new persistent physical storage name.
        directory_name (str): Physical directory component recorded in the archive, including accepted legacy
            names.
        original_path (str): Rooted source spelling anchored on first initialization; link and parent components
            are not resolved, and Windows mapped drives use UNC.
    """

    folder_id: str
    index: int
    directory_name: str
    original_path: str


@dataclass(frozen=True)
class BackupArchiveManifest:
    """Validated metadata used to interpret a snapshot backup independently of its filename.

    Attributes:
        snapshot_id (str): Snapshot ID expected in metadata and used for the destination directory.
        backup_type (BackupType): Whether to archive live associated directories (AD) or the stored snapshot tree
            (SD).
        prefix (str): Backup filename prefix recorded unchanged in the archive manifest.
        is_export (bool): Whether the backup uses the existing export naming convention.
        created_at (datetime): Backup creation timestamp parsed from metadata/filename, or None when unrecognized;
            no timezone is added.
        os_created (str): Originating platform.system() label used to reject incompatible destructive operations.
        associations (tuple[ArchivedAssociation, ...]): Expected associations in their persisted/archive order.
        snapshot_name (str): Snapshot display label copied into each public search result.
        snapshot_description (str): Snapshot description embedded in a unified backup manifest.
    """

    snapshot_id: str
    backup_type: BackupType
    prefix: str
    is_export: bool
    created_at: datetime
    os_created: str
    associations: tuple[ArchivedAssociation, ...]
    snapshot_name: str
    snapshot_description: str


def build_backup_manifest(
    snapshot: Snapshot,
    backup_type: BackupType,
    prefix: str,
    is_export: bool,
    timestamp: str,
    association_subset: Iterable[SnapDirAssociation] | None = None,
) -> dict:
    """Create the JSON-compatible manifest shared by AD and SD backups.

    Args:
        snapshot (Snapshot): Snapshot model used or mutated by this operation; association identities are retained
            where documented.
        backup_type (BackupType): Whether to archive live associated directories (AD) or the stored snapshot tree
            (SD).
        prefix (str): Backup filename prefix recorded unchanged in the archive manifest.
        is_export (bool): Whether the backup uses the existing export naming convention.
        timestamp (str): Creation timestamp in YYYYMMDD_HHMMSS format using the existing naive/local naming
            convention.
        association_subset (Iterable[SnapDirAssociation] | None): Optional subset of snapshot associations
            represented by this archive. When omitted, every association is recorded as before.

    Returns:
        dict: JSON-compatible unified v1 manifest with snapshot identity, origin OS, timestamp and association
            storage paths.

    Raises:
        ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
        TypeError: An argument or mutable model field has a type rejected by this contract.
    """
    if backup_type == BackupType.ASSOCIATED_DIRECTORIES:
        type_name = "associated_directories"
    elif backup_type == BackupType.SNAPSHOT_DIRECTORY:
        type_name = "snapshot_directory"
    else:
        raise ValueError(f"Unsupported backup type: {backup_type}")
    if not isinstance(prefix, str):
        raise TypeError("Backup prefix must be a string.")
    if type(is_export) is not bool:
        raise TypeError("Backup export flag must be a boolean.")
    if not isinstance(snapshot.os_created, str) or not snapshot.os_created:
        raise ValueError("Snapshot must record its originating OS before it can be backed up.")
    if not isinstance(timestamp, str):
        raise TypeError("Backup timestamp must be a string.")
    datetime.strptime(timestamp, "%Y%m%d_%H%M%S")

    archived_associations = []
    source_associations = snapshot.directories if association_subset is None else association_subset
    for association in source_associations:
        if association.directory_name in {BACKUP_MANIFEST_NAME, LEGACY_ASSOCIATED_DIRECTORIES_MANIFEST}:
            raise ValueError(f"Association storage name conflicts with reserved backup manifest '{BACKUP_MANIFEST_NAME}'.")
        archived_associations.append(
            {
                "folder_id": association.folder_id,
                "index": association.index,
                "directory_name": association.directory_name,
                "original_path": association.original_path,
            }
        )

    return {
        "format": BACKUP_MANIFEST_FORMAT,
        "version": BACKUP_MANIFEST_VERSION,
        "backup_type": type_name,
        "snapshot_id": snapshot.id,
        "snapshot_name": snapshot.name,
        "snapshot_description": snapshot.desc,
        "os_created": snapshot.os_created,
        "prefix": prefix,
        "is_export": is_export,
        "created_at": timestamp,
        "associations": archived_associations,
    }


def parse_backup_manifest(data: object) -> BackupArchiveManifest:
    """Validate a parsed JSON manifest and return its typed archive metadata.

    Args:
        data (object): Decoded JSON value or metadata mapping; fields are validated without implicit schema
            coercion.

    Returns:
        BackupArchiveManifest: Validated typed unified manifest; original archive order and path spellings are
            retained.

    Raises:
        ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
    """
    if not isinstance(data, dict) or data.get("format") != BACKUP_MANIFEST_FORMAT or type(data.get("version")) is not int or data["version"] != BACKUP_MANIFEST_VERSION:
        raise ValueError("Unsupported or invalid snapshot backup manifest format.")

    type_map = {
        "associated_directories": BackupType.ASSOCIATED_DIRECTORIES,
        "snapshot_directory": BackupType.SNAPSHOT_DIRECTORY,
    }
    type_name = data.get("backup_type")
    if not isinstance(type_name, str) or type_name not in type_map:
        raise ValueError("Snapshot backup manifest contains an invalid backup type.")

    snapshot_id = data.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not snapshot_id:
        raise ValueError("Snapshot backup manifest has no snapshot ID.")
    validate_directory_component(snapshot_id, "backup snapshot ID")

    snapshot_name = data.get("snapshot_name")
    snapshot_description = data.get("snapshot_description")
    os_created = data.get("os_created")
    prefix = data.get("prefix")
    is_export = data.get("is_export")
    if not isinstance(snapshot_name, str) or not isinstance(snapshot_description, str):
        raise ValueError("Snapshot backup manifest contains invalid snapshot metadata.")
    if not isinstance(os_created, str) or not os_created:
        raise ValueError("Snapshot backup manifest has no originating OS.")
    if not isinstance(prefix, str) or type(is_export) is not bool:
        raise ValueError("Snapshot backup manifest contains invalid filename metadata.")

    created_at_value = data.get("created_at")
    if not isinstance(created_at_value, str):
        raise ValueError("Snapshot backup manifest has no creation timestamp.")
    try:
        created_at = datetime.strptime(created_at_value, "%Y%m%d_%H%M%S")
    except ValueError as error:
        raise ValueError("Snapshot backup manifest contains an invalid creation timestamp.") from error

    associations = parse_associations(data.get("associations"), MODERN_ASSOCIATIONS)

    return BackupArchiveManifest(
        snapshot_id=snapshot_id,
        backup_type=type_map[type_name],
        prefix=prefix,
        is_export=is_export,
        created_at=created_at,
        os_created=os_created,
        associations=tuple(associations),
        snapshot_name=snapshot_name,
        snapshot_description=snapshot_description,
    )


@dataclass(frozen=True)
class AssociationManifestPolicy:
    """Name format-specific validation messages without changing accepted values.

    Attributes:
        subject (str): Prefix for field/index/path errors.
        entry_error (str): Error for a non-object association entry.
        identity_error (str): Error for a missing/non-string association ID.
        directory_label (str): Field label passed to the component validator.
        reserved_error (str): Error for a reserved manifest name used as a directory.
        duplicate_error (str): Error for duplicate association IDs or storage names.
    """

    subject: str
    entry_error: str
    identity_error: str
    directory_label: str
    reserved_error: str
    duplicate_error: str


MODERN_ASSOCIATIONS = AssociationManifestPolicy(
    "Snapshot backup manifest",
    "Snapshot backup manifest association entries must be objects.",
    "Snapshot backup manifest contains an invalid association ID.",
    "backup association directory name",
    "Snapshot backup manifest name conflicts with an association directory.",
    "Snapshot backup manifest contains duplicate association IDs or names.",
)
LEGACY_ASSOCIATIONS = AssociationManifestPolicy(
    "Associated-directories manifest",
    "Associated-directories manifest entries must be objects.",
    "Associated-directories manifest contains an invalid folder ID.",
    "archive association directory name",
    "Associated-directories manifest name conflicts with an archived association.",
    "Associated-directories manifest contains duplicate association identities or names.",
)


def parse_associations(raw_associations: object, policy: AssociationManifestPolicy) -> list[ArchivedAssociation]:
    """Decode association entries using common rules and format-specific messages.

    Args:
        raw_associations (object): Decoded associations field; must be a list of objects.
        policy (AssociationManifestPolicy): Vocabulary belonging to the manifest format.

    Returns:
        list[ArchivedAssociation]: Associations in archive order, with original lexical path spellings and unique
            IDs/storage names. Inputs are not normalized.

    Raises:
        ValueError: If the list or an entry is invalid. Validation order remains ID, index, directory name, source
            path, then duplicate identity/name checks.
    """
    if not isinstance(raw_associations, list):
        raise ValueError(f"{policy.subject} has no association list.")
    associations = []
    seen_ids = set()
    seen_names = set()
    for raw in raw_associations:
        if not isinstance(raw, dict):
            raise ValueError(policy.entry_error)
        folder_id = raw.get("folder_id")
        index = raw.get("index")
        directory_name = raw.get("directory_name")
        original_path = raw.get("original_path")

        # Keep field checks ordered: callers rely on the first invalid field reported.
        if not isinstance(folder_id, str) or not folder_id:
            raise ValueError(policy.identity_error)
        if type(index) is not int or index < 0:
            raise ValueError(f"{policy.subject} contains an invalid index for '{folder_id}'.")
        validate_directory_component(directory_name, policy.directory_label)
        if directory_name in {BACKUP_MANIFEST_NAME, LEGACY_ASSOCIATED_DIRECTORIES_MANIFEST}:
            raise ValueError(policy.reserved_error)
        if not isinstance(original_path, str) or not original_path or "\x00" in original_path:
            raise ValueError(f"{policy.subject} contains an invalid original path for '{folder_id}'.")
        if not Path(original_path).is_absolute() and not PureWindowsPath(original_path).is_absolute():
            raise ValueError(f"{policy.subject} path for '{folder_id}' must be absolute.")

        # Duplicate checks follow all field checks and preserve the input order.
        if folder_id in seen_ids or directory_name in seen_names:
            raise ValueError(policy.duplicate_error)
        seen_ids.add(folder_id)
        seen_names.add(directory_name)
        associations.append(ArchivedAssociation(folder_id, index, directory_name, original_path))
    return associations


def association_identities(associations: Iterable[SnapDirAssociation | ArchivedAssociation]) -> set[tuple[str, int, str]]:
    """Compare exported associations using stable ID, index and physical storage name.

    Args:
        associations (Iterable[SnapDirAssociation | ArchivedAssociation]): Domain or archived associations whose
            three identity fields should be compared.

    Returns:
        set[tuple[str, int, str]]: Identity triples, independent of enumeration order. Domain directory_name
            validation retains its existing model side effects.
    """
    return {(item.folder_id, item.index, item.directory_name) for item in associations}


def parse_legacy_associations_manifest(data: object) -> tuple[str, str | None, list[ArchivedAssociation]]:
    """Read a version 1 or 2 AD manifest written before the unified backup format.

    Args:
        data (object): Decoded JSON value or metadata mapping; fields are validated without implicit schema
            coercion.

    Returns:
        tuple[str, str | None, list[ArchivedAssociation]]: Legacy snapshot ID, optional origin OS and ordered
            association records, retaining v1/v2 acceptance rules.

    Raises:
        ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
    """
    if not isinstance(data, dict) or data.get("format") != LEGACY_ASSOCIATED_DIRECTORIES_MANIFEST_FORMAT or type(data.get("version")) is not int or data["version"] not in {1, 2}:
        raise ValueError("Unsupported or invalid associated-directories manifest format.")
    origin_os = data.get("os_created")
    if origin_os is not None and (not isinstance(origin_os, str) or not origin_os):
        raise ValueError("Associated-directories manifest contains an invalid originating OS.")
    if data["version"] == 2 and origin_os is None:
        raise ValueError("Associated-directories manifest does not record its originating OS.")
    snapshot_id = data.get("snapshot_id")
    if not isinstance(snapshot_id, str) or not snapshot_id:
        raise ValueError("Associated-directories manifest has no snapshot ID.")
    validate_directory_component(snapshot_id, "backup snapshot ID")
    associations = parse_associations(data.get("associations"), LEGACY_ASSOCIATIONS)
    return snapshot_id, origin_os, associations
