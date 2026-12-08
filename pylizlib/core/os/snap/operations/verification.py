"""Verify captured snapshot trees against their persisted integrity manifests."""

from typing import cast

from pylizlib.core.os.snap.domain import SnapDirAssociation
from pylizlib.core.os.snap.integrity import (
    IntegrityManifest,
    SnapshotIntegrityError,
    assert_manifest_matches,
    build_integrity_manifest,
    validate_integrity_manifest,
)
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_detail, report_phase, report_progress
from pylizlib.core.os.snap.storage.context import SnapshotStorage


class SnapshotIntegrityVerifier:
    """Scan stored association trees and compare them with the captured manifests."""

    def __init__(self, storage: SnapshotStorage):
        """Bind the snapshot and its already validated stored paths.

        Args:
            storage (SnapshotStorage): Snapshot metadata and contained paths used by the verifier.

        Returns:
            None: The verifier retains the supplied storage context.
        """
        self.storage = storage

    def verify(self) -> None:
        """Hash every stored association and raise when any tree cannot be verified.

        Returns:
            None: All stored association trees match their persisted manifests.

        Raises:
            SnapshotIntegrityError: A legacy association has no manifest, or a stored tree differs from its manifest.
            OSError: Stored data cannot be read.
            ValueError: A stored path is unsafe or contains a link or special file.
        """
        self.storage.snapshot.validate()
        self.storage.root_path()
        work: list[tuple[SnapDirAssociation, IntegrityManifest, int]] = []
        total_work = 0
        for association in self.storage.snapshot.directories:
            manifest = association.integrity_manifest
            if manifest is None:
                raise SnapshotIntegrityError(f"Snapshot association '{association.folder_id}' has no integrity manifest and cannot be verified.")
            validate_integrity_manifest(manifest)
            file_bytes = sum(cast(int, entry["size"]) for entry in manifest.values() if entry["type"] == "file")
            work.append((association, manifest, file_bytes))

            # One extra work unit ensures even empty associations advance the progress bar.
            total_work += file_bytes + 1

        report_phase(SnapshotOperationPhase.VERIFYING, progress=0)
        if not work:
            report_progress(100)
            return

        completed_work = 0
        failures: list[str] = []
        for association, expected, expected_bytes in work:
            report_detail(association.folder_id)

            def report_bytes_hashed(bytes_hashed: int) -> None:
                """Map one association's byte scan into the aggregate integer percentage.

                Args:
                    bytes_hashed (int): Cumulative file bytes hashed in this association.

                Returns:
                    None: The aggregate verification progress has been updated.
                """
                bounded_bytes = min(bytes_hashed, expected_bytes)
                percentage = int((completed_work + bounded_bytes) * 100 / total_work)
                report_progress(min(99, percentage))

            try:
                observed = build_integrity_manifest(
                    self.storage.child_path(association.directory_name),
                    progress_callback=report_bytes_hashed,
                )
                assert_manifest_matches(expected, observed)
            except (OSError, ValueError, SnapshotIntegrityError) as error:
                failures.append(f"{association.folder_id} ({association.directory_name}): {error}")

            completed_work += expected_bytes + 1
            report_progress(int(completed_work * 100 / total_work))

        if failures:
            details = "; ".join(failures[:10])
            if len(failures) > 10:
                details += f"; and {len(failures) - 10} more association error(s)"
            raise SnapshotIntegrityError(f"Snapshot '{self.storage.snapshot.id}' failed integrity verification: {details}")
