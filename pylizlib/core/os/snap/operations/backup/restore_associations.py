"""Stage and publish restored local associations through their journal."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.operations.backup.inspection import _ArchiveMetadata
from pylizlib.core.os.snap.operations.backup.planning import AssociationRestoreTask, RestorePlanner
from pylizlib.core.os.snap.operations.backup.verification import validate_staged_restore_paths
from pylizlib.core.os.snap.operations.destinations import validate_destructive_destinations
from pylizlib.core.os.snap.storage.coordination import coordinated
from pylizlib.core.os.snap.storage.recovery.models import ReplacementEntry
from pylizlib.core.os.snap.storage.recovery.swaps import publish_replacements
from pylizlib.core.os.snap.storage.transactions import SnapshotTransactionJournal
from pylizlib.core.os.snap.storage.tree import assert_no_symlinks


class AssociationRestorer:
    """Stage every AD copy before publishing targets under the existing journal.

    Attributes:
        planner (RestorePlanner): Restore planner owning current settings, catalogue scope and legacy metadata
            lookup.
        path_catalogue (Path): Catalogue root retained by this collaborator.
        settings (SnapshotSettings): Mutable snapshot settings retained by reference; no defensive copy is made.
    """

    def __init__(self, planner: RestorePlanner):
        """Reuse the planner's current settings, lookup and catalogue scope.

        Args:
            planner (RestorePlanner): Restore planner owning current settings, catalogue scope and legacy metadata
                lookup.

        Returns:
            None: No return value.
        """
        self.planner = planner
        self.path_catalogue = planner.path_catalogue
        self.settings = planner.settings

    @coordinated("path_catalogue")
    def restore(
        self,
        metadata: _ArchiveMetadata,
        temp_dir_path: Path,
        destination_mapping: Mapping[str, str | Path] | None = None,
        *,
        archive_path: Path | None = None,
    ) -> None:
        """Revalidate extracted AD contents and execute the resulting plan.

        Args:
            metadata (_ArchiveMetadata): Backup identity and embedded association metadata.
            temp_dir_path (Path): Extraction root owned by the surrounding temporary-directory context.
            destination_mapping (Mapping[str, str | Path] | None): Overrides keyed by stable folder_id; unmapped AD
                associations retain their archived source paths.
            archive_path (Path | None): Input ZIP to keep outside the restored directories.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.
        """
        associations, origin_os = self.planner.associations_from(metadata)
        tasks = self.planner.build(temp_dir_path, associations, destination_mapping, metadata.manifest_name, origin_os)
        self.execute(tasks, archive_path=archive_path)

    @coordinated("path_catalogue")
    def execute(self, tasks: list[AssociationRestoreTask], *, archive_path: Path | None = None) -> None:
        """Persist recovery paths, stage every copy, publish, then finalize.

        Args:
            tasks (list[AssociationRestoreTask]): Complete AD restore plan with distinct extracted source, sibling
                staging, target and backup paths.
            archive_path (Path | None): Input ZIP to keep outside the restored directories.

        Returns:
            None: No return value.

        Raises:
            SnapshotBusyError: Another operation owns the catalogue, or an observer attempts a modifying call.

        Notes:
            Every owned path is journaled before copying. All copies finish before the first destination swap. Failure
            follows the existing rollback decision, while final cleanup runs only after committed state.
        """
        journal = SnapshotTransactionJournal.begin(self.path_catalogue, "restore_associations_manifest", {"entries": []})

        # Journal all owned paths before creating the first staging copy.
        try:
            entries: list[ReplacementEntry] = [
                {
                    "folder_id": task.folder_id,
                    "stage": task.staged_dir.as_posix(),
                    "destination": task.destination.as_posix(),
                    "backup": task.backup_dest.as_posix(),
                    "had_original": task.had_original,
                }
                for task in tasks
            ]
            journal.update_payload(entries=entries)

            # Complete every copy before making the first target visible.
            report_phase(SnapshotOperationPhase.COPYING)
            self._stage_copies(tasks)
            validate_destructive_destinations(
                [(task.folder_id, task.destination) for task in tasks],
                catalogue_path=self.path_catalogue,
                origin_os=None,
                operation="publish restored associations",
                backup_path=self.settings.backup_path,
                archive_path=archive_path,
            )
            publish_replacements(journal)

            # Preserve the two existing durable decisions before cleanup.
            journal.set_state("commit_decided")
            journal.set_state("committed")
        except Exception as e:
            logger.error(f"Failed to restore associated directories: {e}. Rolling back.")
            try:
                journal.decide_rollback()
            except Exception as rollback_error:
                e.add_note(f"Persistent recovery journal retained at '{journal.path}': {rollback_error}")
            raise IOError(f"Failed to restore associated directories: {e}") from e

        journal.finalize([path for task in tasks for path in (task.backup_dest, task.staged_dir)], "Associated-directories restore")

    def _stage_copies(self, tasks: list[AssociationRestoreTask]) -> None:
        """Copy validated extracted roots to their target-volume staging siblings.

        Args:
            tasks (list[AssociationRestoreTask]): Complete AD restore plan with distinct extracted source, sibling
                staging, target and backup paths.

        Returns:
            None: No return value.
        """
        for task in tasks:
            assert_no_symlinks(task.extracted_dir)
            self.settings.copy_strategy.copy_directory(task.extracted_dir, task.staged_dir)
            validate_staged_restore_paths(task.extracted_dir, task.staged_dir)
