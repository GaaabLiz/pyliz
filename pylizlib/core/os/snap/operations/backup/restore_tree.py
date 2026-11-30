"""Validate and publish the stored snapshot tree from a backup ZIP."""

from __future__ import annotations

from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import SnapshotSettings
from pylizlib.core.os.snap.operations.backup.associations import association_identities
from pylizlib.core.os.snap.operations.backup.inspection import _ArchiveMetadata
from pylizlib.core.os.snap.operations.backup.verification import validate_staged_restore_paths
from pylizlib.core.os.snap.operations.destinations import validate_associations_outside_backups, validate_backup_separation
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.paths import assert_no_operational_storage, get_snapshot_path
from pylizlib.core.os.snap.storage.publication import publish_snapshot_tree, validate_staged_snapshot_tree


class SnapshotTreeRestorer:
    """Verify and publish the stored tree of an SD backup.

    Attributes:
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
    """

    def __init__(self, path_catalogue: Path, settings: SnapshotSettings):
        """Bind snapshot-tree publication policy.

        Args:
            path_catalogue (Path): Catalogue root retained by this collaborator.
            settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.

        Returns:
            None: No return value.
        """
        self.path_catalogue = path_catalogue
        self.settings = settings

    @coordinated("path_catalogue")
    def restore(self, temp_dir_path: Path, metadata: _ArchiveMetadata, *, archive_path: Path | None = None) -> None:
        """Replace a complete snapshot root after checking its embedded identity and associations.

        Args:
            temp_dir_path (Path): Extraction root owned by the surrounding temporary-directory context.
            metadata (_ArchiveMetadata): Validated archive interpretation or staged JSON names used by this operation.
            archive_path (Path | None): Input ZIP to keep outside the replaced snapshot tree.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
            OSError: Staging validation or publication fails; the cause identifies missing data, integrity mismatch
                or the underlying filesystem failure. The previous snapshot is retained before commit.
        """
        assert_no_operational_storage(temp_dir_path)
        json_path = temp_dir_path / self.settings.json_filename
        if not json_path.is_file():
            raise ValueError(f"Snapshot-directory backup does not contain '{self.settings.json_filename}'.")

        restored_snapshot = SnapshotSerializer.from_json(json_path)
        if metadata.info.snapshot_id is not None and restored_snapshot.id != metadata.info.snapshot_id:
            raise ValueError("Snapshot-directory JSON ID does not match the archive metadata.")
        if metadata.associations is not None:
            archived_associations = association_identities(metadata.associations)
            snapshot_associations = association_identities(restored_snapshot.directories)
            if archived_associations != snapshot_associations:
                raise ValueError("Snapshot-directory associations do not match the archive metadata.")
        destination = get_snapshot_path(restored_snapshot.id, self.path_catalogue)
        validate_backup_separation([destination], self.settings.backup_path, archive_path=archive_path)
        validate_associations_outside_backups(restored_snapshot, self.settings.backup_path)
        if metadata.manifest_name is not None:
            (temp_dir_path / metadata.manifest_name).unlink(missing_ok=True)

        def validate_restore(staged_path: Path) -> None:
            """Verify the actual staged copy before moving the previous snapshot.

            Args:
                staged_path (Path): Complete private snapshot copy selected for publication.

            Returns:
                None: When identity, association completeness and recorded integrity all agree.

            Raises:
                ValueError: The staged associations differ from the validated archive metadata.
                FileNotFoundError: A declared association is missing.
                SnapshotIntegrityError: Staged association content differs from its recorded manifest.
            """
            validate_staged_restore_paths(temp_dir_path, staged_path)
            actual = validate_staged_snapshot_tree(staged_path, restored_snapshot.id, self.settings.json_filename)
            if association_identities(actual.directories) != association_identities(restored_snapshot.directories):
                raise ValueError("Staged snapshot associations changed while copying the backup.")
            validate_backup_separation([destination], self.settings.backup_path, archive_path=archive_path)

        try:
            publish_snapshot_tree(
                temp_dir_path,
                restored_snapshot.id,
                self.path_catalogue,
                replace_existing=True,
                prepare_staging=validate_restore,
                copy_strategy=self.settings.copy_strategy,
                operation="Snapshot-directory restore",
            )
        except Exception as e:
            logger.error(f"Failed to restore snapshot directory: {e}. Rolling back.")
            raise IOError(f"Failed to restore snapshot directory: {e}") from e
