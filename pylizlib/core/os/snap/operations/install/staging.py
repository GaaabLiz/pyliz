"""Check and copy stored associations into installation staging directories."""

import shutil

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.callbacks import MessageCallback, SnapshotPercentCallback, report_directory_progress
from pylizlib.core.os.snap.integrity import SnapshotIntegrityError
from pylizlib.core.os.snap.operations.install.planning import InstallReplacement
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.tree import assert_no_symlinks


def validate_install_sources(storage: SnapshotStorage) -> None:
    """Check stored source directories and whether their manifests permit installation.

    Args:
        storage (SnapshotStorage): Snapshot and layout from which the installer reads its copies.

    Returns:
        None: The sources can proceed to staging and content verification.

    Raises:
        FileNotFoundError: A stored association directory is missing.
        SnapshotIntegrityError: An association has no manifest and unverified installation is disabled.
    """
    for association in storage.snapshot.directories:
        source_dir = storage.child_path(association.directory_name)
        if not source_dir.exists() or not source_dir.is_dir():
            raise FileNotFoundError(f"Source directory '{source_dir}' does not exist inside the snapshot.")
        assert_no_symlinks(source_dir)
        if association.integrity_manifest is None:
            if not storage.settings.allow_unverified_legacy_snapshots:
                raise SnapshotIntegrityError(f"Snapshot association '{association.folder_id}' has no integrity manifest; refusing unverified installation.")
            logger.warning(
                "Snapshot association '%s' has no integrity manifest; content verification is unavailable.",
                association.folder_id,
            )


def stage_install_copies(
    storage: SnapshotStorage,
    replacements: list[InstallReplacement],
    directory_count: int,
    progress_callback: SnapshotPercentCallback | None,
    message_callback: MessageCallback | None,
) -> None:
    """Copy each stored association to staging with its expected manifest.

    Args:
        storage (SnapshotStorage): Stored sources and configured copy strategy.
        replacements (list[InstallReplacement]): Ordered staging directories paired with association IDs.
        directory_count (int): Association count used to weight aggregate progress.
        progress_callback (SnapshotPercentCallback | None): Observer for aggregate copy percentage.
        message_callback (MessageCallback | None): Status observer for the copy strategy.

    Returns:
        None: All staging copies can proceed to publication.

    Raises:
        SnapshotIntegrityError: A stored copy did not match its manifest.
        RuntimeError: Staging a copy failed, with the originating error retained as the cause.
    """
    associations = {association.folder_id: association for association in storage.snapshot.directories}
    for index, replacement in enumerate(replacements):
        association = associations[replacement.folder_id]
        source_dir = storage.child_path(association.directory_name)
        staging_dir = replacement.staging_dir

        def copy_progress(copied_bytes: int, total_bytes: int) -> None:
            """Report the current copy's contribution to installation progress.

            Args:
                copied_bytes (int): Bytes copied so far for the current directory.
                total_bytes (int): Total bytes reported by the copy strategy.

            Returns:
                None: The observer receives aggregate integer progress.
            """
            report_directory_progress(progress_callback, index, directory_count, copied_bytes, total_bytes)

        logger.info(f"Copying '{source_dir}' to staging '{staging_dir}'")
        try:
            assert_no_symlinks(source_dir)
            storage.settings.copy_strategy.copy_directory(
                source_dir,
                staging_dir,
                progress_callback=copy_progress if progress_callback else None,
                message_callback=message_callback,
                expected_manifest=association.integrity_manifest,
            )
            assert_no_symlinks(staging_dir)
        except SnapshotIntegrityError:
            if staging_dir.exists():
                shutil.rmtree(staging_dir)
            raise
        except Exception as error:
            if staging_dir.exists():
                shutil.rmtree(staging_dir)
            raise RuntimeError(f"Failed to copy to staging '{staging_dir}': {error}") from error
