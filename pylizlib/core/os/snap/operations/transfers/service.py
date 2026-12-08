"""Catalogue ZIP import/export independent of the public catalogue implementation."""

import json
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Protocol

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.domain import Snapshot, SnapshotCatalogueImportReport, SnapshotSettings
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.transfers.archive import export_catalogue_zip, prepare_staged_import, read_imported_snapshot
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.archives import extract_zip
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.install_registry import InstalledCopyRegistry
from pylizlib.core.os.snap.storage.paths import assert_no_operational_storage
from pylizlib.core.os.snap.storage.publication import publish_snapshot_tree


class CatalogueQuery(Protocol):
    """Catalogue query capabilities used by import/export; implementations may recover pending work."""

    def _get_all_for_export(self) -> list[Snapshot]:
        """Read all candidate snapshots before replacing the previous export.

        Returns:
            list[Snapshot]: Every recovered snapshot, with errors propagated for any unreadable entry.
        """
        ...

    def exists(self, snap_id: str) -> bool:
        """Use metadata-based catalogue lookup to identify existing IDs.

        Args:
            snap_id (str): Snapshot ID identifying the catalogue entry, rather than its display name.

        Returns:
            bool: Whether the snapshot has usable published metadata.

        Notes:
            The catalogue may recover pending work and then validate metadata; this capability is not equivalent to
            Path.exists().
        """
        ...


class CatalogueTransferService:
    """Import or export snapshot trees while retaining conflict/error policies.

    Attributes:
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
        query (CatalogueQuery): Recovery-aware lookups for exporting and checking import conflicts.
    """

    def __init__(self, path_catalogue: Path, settings: SnapshotSettings, query: CatalogueQuery):
        """Capture current paths/settings and the narrow catalogue query capabilities.

        Args:
            path_catalogue (Path): Catalogue root retained by this collaborator.
            settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
            query (CatalogueQuery): Narrow catalogue query collaborator; its lookups retain existing recovery side
                effects.

        Returns:
            None: No return value.
        """
        self.path_catalogue = path_catalogue
        self.settings = settings
        self.query = query

    @contextmanager
    def _extract_archive(self, zip_path: Path) -> Iterator[Path]:
        """Validate a transfer archive and expose its bounded temporary extraction tree.

        Args:
            zip_path (Path): Existing .zip archive to extract.

        Yields:
            Path: Temporary extraction root, removed when the import finishes.

        Raises:
            ValueError: The path is not an existing .zip file.
            OSError: Staging or extraction fails.
        """
        if not zip_path.is_file() or zip_path.suffix != ".zip":
            raise ValueError(f"Provided path '{zip_path}' is not a valid .zip file.")

        temp_parent = self.settings.archive_temp_directory or self.path_catalogue
        temp_parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix=".archive_staging_", dir=temp_parent) as temp_dir:
            temp_dir_path = Path(temp_dir)
            logger.debug("Extracting snapshot archive=%s staging=%s", zip_path, temp_dir_path)
            report_phase(SnapshotOperationPhase.EXTRACTING)
            try:
                extract_zip(
                    zip_path,
                    temp_dir_path,
                    max_entries=self.settings.max_archive_entries,
                    max_uncompressed_bytes=self.settings.max_archive_uncompressed_bytes,
                    additional_space_paths=[self.path_catalogue],
                )
            except Exception:
                logger.exception("Failed to extract snapshot archive=%s staging=%s", zip_path, temp_dir_path)
                raise
            yield temp_dir_path

    @coordinated("path_catalogue")
    def export_catalogue(self, destination_path: Path, file_name: str = "catalogue_export.zip"):
        """Export the catalogue after verifying the completed ZIP against captured manifests.

        Args:
            destination_path (Path): The folder where the exported zip file will be saved.
            file_name (str): The name for the output zip file.

        Returns:
            Path | None: Published ZIP path, or None when the catalogue has no snapshots.

        Raises:
            SnapshotIntegrityError: An archived snapshot differs from its recorded manifest.
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        logger.info("Exporting snapshot catalogue=%s destination=%s filename=%s", self.path_catalogue, destination_path, file_name)
        result = export_catalogue_zip(self.path_catalogue, self.settings, self.query._get_all_for_export, destination_path, file_name)
        if result is not None:
            logger.info("Exported snapshot catalogue=%s archive=%s", self.path_catalogue, result)
        return result

    @coordinated("path_catalogue")
    def import_catalogue(self, zip_path: Path):
        """Imports all snapshots from a catalogue zip file, skipping existing ones.

        Args:
            zip_path (Path): The path to the catalogue .zip file.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the provided path is not a valid .zip file or contains operational transaction storage.
            IOError: If the zip file fails to extract.
        """
        self.import_catalogue_with_report(zip_path)

    @coordinated("path_catalogue")
    def import_catalogue_with_report(self, zip_path: Path) -> SnapshotCatalogueImportReport:
        """Import the catalogue and record outcomes for each directory entry.

        Args:
            zip_path (Path): Path to a catalogue ZIP archive.

        Returns:
            SnapshotCatalogueImportReport: Published and existing IDs and the reasons for failed directory entries.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: The ZIP is invalid or contains operational transaction storage.
            OSError: The archive cannot be extracted.
        """

        logger.info("Importing snapshot catalogue archive=%s destination=%s", zip_path, self.path_catalogue)
        report = SnapshotCatalogueImportReport()

        # Reject imported recovery instructions before publishing any catalogue entry.
        with self._extract_archive(zip_path) as temp_dir_path:
            assert_no_operational_storage(temp_dir_path)
            for entry in temp_dir_path.iterdir():
                if entry.is_dir():
                    assert_no_operational_storage(entry)

            # Iterate through extracted folders and import them
            for potential_snap_dir in temp_dir_path.iterdir():
                self._import_entry(potential_snap_dir, report)
        logger.info(
            "Finished snapshot catalogue import archive=%s imported=%s skipped=%s failed=%s",
            zip_path,
            len(report.imported),
            len(report.skipped),
            len(report.failed),
        )
        return report

    @coordinated("path_catalogue")
    def import_snapshot(self, zip_path: Path):
        """Imports a snapshot from a zip file into the catalogue.

        Args:
            zip_path (Path): The path to the .zip file to import.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
            ValueError: If the path is not a valid zip file, if the zip is corrupted, if the snapshot.json is missing,
                contains operational transaction storage, or if a snapshot with the same ID already exists.
            IOError: If the zip file fails to extract.
        """

        logger.info("Importing snapshot archive=%s destination=%s", zip_path, self.path_catalogue)

        # Validate the content and get snapshot.
        with self._extract_archive(zip_path) as temp_dir_path:
            snapshot_to_import = read_imported_snapshot(temp_dir_path, self.settings)

            # Check for ID conflict
            if self.query.exists(snapshot_to_import.id):
                raise ValueError(f"A snapshot with the ID '{snapshot_to_import.id}' already exists in the catalogue.")

            self._publish_import(temp_dir_path, snapshot_to_import.id, operation="Snapshot import")
        logger.info("Imported snapshot id=%s", snapshot_to_import.id)

    def _import_entry(self, potential_snap_dir: Path, report: SnapshotCatalogueImportReport) -> None:
        """Import one extracted directory and record its outcome.

        Validate staged snapshots independently of legacy migration. Preserve
        support for historical ID-only entries when migration is disabled.

        Args:
            potential_snap_dir (Path): One extracted batch-import entry; non-directories and invalid entries are
                skipped under legacy policy.
            report (SnapshotCatalogueImportReport): Mutable collections for outcomes of this batch.

        Returns:
            None: No return value.
        """
        if not potential_snap_dir.is_dir():
            return

        json_path = potential_snap_dir / self.settings.json_filename
        if not json_path.is_file():
            report.failed[potential_snap_dir.name] = "Snapshot metadata is missing."
            logger.warning(f"Skipping directory '{potential_snap_dir.name}' as it does not contain a snapshot json file.")
            return

        # Read the ID to skip entries already present before staging.
        try:
            data = json.loads(SnapshotSerializer.read_text(json_path))
            snap_id = data.get("id")
            if not snap_id:
                report.failed[potential_snap_dir.name] = "Snapshot ID is missing from metadata."
                logger.warning(f"Skipping directory '{potential_snap_dir.name}' as snapshot ID is missing from json.")
                return

            # Check for ID conflict
            if self.query.exists(snap_id):
                logger.info(f"Snapshot with ID '{snap_id}' already exists. Skipping import.")
                report.skipped.append(snap_id)
                return

            self._publish_import(potential_snap_dir, snap_id, operation="Catalogue import", batch_metadata=data)
            report.imported.append(snap_id)
            logger.info(f"Successfully imported snapshot with ID '{snap_id}'.")

        except Exception as error:
            report.failed[potential_snap_dir.name] = str(error).strip() or type(error).__name__
            logger.exception("Failed to import snapshot from directory '%s': %s", potential_snap_dir.name, error)

    def _publish_import(self, source: Path, snapshot_id: str, *, operation: str, batch_metadata: dict | None = None) -> None:
        """Reset local installation history, stage the imported tree and publish it.

        Args:
            source (Path): Extracted snapshot tree selected by the import.
            snapshot_id (str): Snapshot ID validated by the import's conflict policy.
            operation (str): Label used in rollback and cleanup diagnostics.
            batch_metadata (dict | None): Raw batch entry metadata, used to recognize historical ID-only entries.

        Returns:
            None: The staged tree has been published to the catalogue.
        """
        InstalledCopyRegistry.for_catalogue(self.path_catalogue, self.settings).set(snapshot_id, [])

        # ID-only batch entries are accepted without model validation when legacy migration is disabled.
        id_only = batch_metadata is not None and batch_metadata.keys() == {"id"}
        prepare_staging = None
        if not id_only or self.settings.allow_unverified_legacy_snapshots:
            prepare_staging = partial(prepare_staged_import, snapshot_id=snapshot_id, settings=self.settings)

        publish_snapshot_tree(
            source,
            snapshot_id,
            self.path_catalogue,
            prepare_staging=prepare_staging,
            copy_strategy=self.settings.copy_strategy,
            operation=operation,
        )
