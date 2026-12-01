"""Read captured and live snapshot folders and assemble differences for clients."""

import hashlib
import platform
from difflib import unified_diff
from pathlib import Path

from pylizlib.core.data.text.encoding import EncodingDetector
from pylizlib.core.os.filesystem.fingerprints import fingerprint_tree
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.domain import (
    Snapshot,
    SnapshotAssociationComparison,
    SnapshotComparedFile,
    SnapshotComparisonReport,
    SnapshotDiffStatus,
    SnapshotModifiedFile,
)
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_detail, report_phase, report_progress
from pylizlib.core.os.snap.storage.paths import get_snapshot_child_path

_PREVIEW_FILE_BYTES = 128 * 1024
_PREVIEW_FILE_LINES = 2_000
_PREVIEW_REPORT_CHARS = 1_000_000


class SnapshotComparisonService:
    """Compare one snapshot under its catalogue's read lease."""

    def compare(self, snapshot: Snapshot, catalogue_path: Path) -> SnapshotComparisonReport:
        """Compare every captured association against the current local directory.

        Args:
            snapshot (Snapshot): Persisted snapshot loaded by the catalogue.
            catalogue_path (Path): Root containing the captured association trees.

        Returns:
            SnapshotComparisonReport: Deterministically ordered changes or scan errors for each folder.

        Raises:
            RuntimeError: The snapshot was created on a different operating system.
        """
        if snapshot.os_created != platform.system():
            raise RuntimeError(f"Cannot compare local folders: snapshot was created on {snapshot.os_created}, but current OS is {platform.system()}.")

        report_phase(SnapshotOperationPhase.READING)
        results = []
        preview_budget = _PREVIEW_REPORT_CHARS
        for index, association in enumerate(snapshot.directories, 1):
            local = Path(association.original_path)
            report_detail(str(local))
            try:
                if not local.is_absolute():
                    raise ValueError(f"Local folder '{local}' is not an absolute path.")
                assert_no_link_components(local)
                captured = get_snapshot_child_path(snapshot.folder_name, catalogue_path, association.directory_name)
                changes, preview_budget = self._compare_folder(association.folder_id, captured, local, preview_budget)
            except (OSError, ValueError) as error:
                changes = SnapshotAssociationComparison(association.folder_id, local, error=str(error) or type(error).__name__)
            results.append(changes)
            report_progress(index * 100 // len(snapshot.directories))
        return SnapshotComparisonReport(snapshot.id, snapshot.name, tuple(results))

    def _compare_folder(self, folder_id: str, captured: Path, local: Path, preview_budget: int) -> tuple[SnapshotAssociationComparison, int]:
        """Classify byte-level changes and add bounded previews for modified files.

        Args:
            folder_id (str): Stable ID of the folder association.
            captured (Path): Stored tree.
            local (Path): Original local tree.
            preview_budget (int): Remaining text characters for the whole report.

        Returns:
            tuple[SnapshotAssociationComparison, int]: This folder's changes and updated preview budget.
        """
        previous = {path: (digest, int(size)) for path, (digest, size) in fingerprint_tree(captured).items() if digest != "directory"}
        current = {path: (digest, int(size)) for path, (digest, size) in fingerprint_tree(local).items() if digest != "directory"}
        added = tuple(SnapshotComparedFile(path, current[path][1]) for path in sorted(current.keys() - previous.keys()))
        removed = tuple(SnapshotComparedFile(path, previous[path][1]) for path in sorted(previous.keys() - current.keys()))
        modified = []
        for path in sorted(previous.keys() & current.keys()):
            old_digest, old_size = previous[path]
            new_digest, new_size = current[path]
            if (old_digest, old_size) == (new_digest, new_size):
                continue
            if max(old_size, new_size) > _PREVIEW_FILE_BYTES:
                status, diff = SnapshotDiffStatus.TOO_LARGE, None
            elif preview_budget <= 0:
                status, diff = SnapshotDiffStatus.BUDGET_EXHAUSTED, None
            else:
                status, diff = self._text_diff(captured / path, local / path, old_digest, new_digest)
                if diff is not None:
                    if len(diff) > preview_budget:
                        status, diff = SnapshotDiffStatus.BUDGET_EXHAUSTED, None
                        preview_budget = 0
                    else:
                        preview_budget -= len(diff)
            modified.append(SnapshotModifiedFile(path, old_size, new_size, status, diff))
        return SnapshotAssociationComparison(folder_id, local, added, tuple(modified), removed), preview_budget

    def _text_diff(self, captured: Path, local: Path, captured_digest: str, local_digest: str) -> tuple[SnapshotDiffStatus, str | None]:
        """Generate an archived-to-local unified diff for two small text files.

        Args:
            captured (Path): Stored file.
            local (Path): Current file.
            captured_digest (str): SHA-256 observed during the stored-tree scan.
            local_digest (str): SHA-256 observed during the local-tree scan.

        Returns:
            tuple[SnapshotDiffStatus, str | None]: Preview availability and formatted diff.
        """
        previous = self._read_text(captured, captured_digest)
        current = self._read_text(local, local_digest)
        if previous is None or current is None:
            return SnapshotDiffStatus.BINARY, None
        if previous == current:
            return SnapshotDiffStatus.ENCODING_ONLY, None
        old_lines = previous.splitlines(keepends=True)
        new_lines = current.splitlines(keepends=True)
        if max(len(old_lines), len(new_lines)) > _PREVIEW_FILE_LINES:
            return SnapshotDiffStatus.TOO_LARGE, None

        diff = unified_diff(old_lines, new_lines, fromfile="snapshot", tofile="local")
        return SnapshotDiffStatus.TEXT, "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)

    @staticmethod
    def _read_text(path: Path, digest: str) -> str | None:
        """Read a bounded preview and verify it still represents the scanned file.

        Args:
            path (Path): Regular file previously observed in a tree scan.
            digest (str): SHA-256 digest of the scanned content.

        Returns:
            str | None: Decoded text, or None for binary or undecodable content.

        Raises:
            OSError: The file could not be read or changed since it was scanned.
        """
        assert_no_link_components(path)
        with path.open("rb") as stream:
            contents = stream.read(_PREVIEW_FILE_BYTES + 1)
        if len(contents) > _PREVIEW_FILE_BYTES or hashlib.sha256(contents).hexdigest() != digest:
            raise OSError(f"File '{path}' changed during comparison.")
        detector = EncodingDetector()
        decision = detector.detect_sample(contents)
        if not decision.binary:
            try:
                text = contents.decode(decision.encoding)
            except UnicodeDecodeError:
                return None
            if not detector.looks_binary(contents, text, allow_nul=decision.encoding.startswith(("utf-16", "utf-32"))):
                return text
        return None
