"""Read captured and live snapshot folders and assemble differences for clients."""

import hashlib
import os
import platform
import stat
from difflib import SequenceMatcher, unified_diff
from itertools import zip_longest
from pathlib import Path

from pylizlib.core.data.text.encoding import EncodingDetector
from pylizlib.core.os.filesystem.atomic import AtomicFile
from pylizlib.core.os.filesystem.fingerprints import fingerprint_tree
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.domain import (
    SnapDirAssociation,
    Snapshot,
    SnapshotAssociationComparison,
    SnapshotComparedFile,
    SnapshotComparisonReport,
    SnapshotDiffStatus,
    SnapshotFileComparison,
    SnapshotModifiedFile,
    SnapshotTextDiffRow,
)
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_detail, report_phase, report_progress
from pylizlib.core.os.snap.storage.paths import get_snapshot_child_path

_PREVIEW_FILE_BYTES = 128 * 1024
_PREVIEW_FILE_LINES = 2_000
_PREVIEW_REPORT_CHARS = 1_000_000


class SnapshotComparisonService:
    """Compare one snapshot under its catalogue's read lease."""

    def compare(self, snapshot: Snapshot, catalogue_path: Path, *, include_text_previews: bool = True) -> SnapshotComparisonReport:
        """Compare every captured association against the current local directory.

        Args:
            snapshot (Snapshot): Persisted snapshot loaded by the catalogue.
            catalogue_path (Path): Root containing the captured association trees.
            include_text_previews (bool): Generate unified previews in the folder report.

        Returns:
            SnapshotComparisonReport: Deterministically ordered changes or scan errors for each folder.

        Raises:
            RuntimeError: The snapshot was created on a different operating system.
        """
        self._require_native_snapshot(snapshot)

        report_phase(SnapshotOperationPhase.READING)
        results = []
        preview_budget = _PREVIEW_REPORT_CHARS
        for index, association in enumerate(snapshot.directories, 1):
            local = Path(association.original_path)
            report_detail(str(local))
            try:
                captured, local = self._folder_paths(snapshot, catalogue_path, association)
                changes, preview_budget = self._compare_folder(association.folder_id, captured, local, preview_budget, include_text_previews)
            except (OSError, ValueError) as error:
                changes = SnapshotAssociationComparison(association.folder_id, local, error=str(error) or type(error).__name__)
            results.append(changes)
            report_progress(index * 100 // len(snapshot.directories))
        return SnapshotComparisonReport(snapshot.id, snapshot.name, tuple(results))

    def compare_file(self, snapshot: Snapshot, catalogue_path: Path, folder_id: str, relative_path: str) -> SnapshotFileComparison:
        """Load both versions of one file for a read-only side-by-side view.

        Args:
            snapshot (Snapshot): Persisted snapshot loaded by the catalogue.
            catalogue_path (Path): Root containing the captured association trees.
            folder_id (str): Stable identifier of the associated folder.
            relative_path (str): POSIX relative path below the associated folder.

        Returns:
            SnapshotFileComparison: Full aligned lines for bounded text, or a status explaining their absence.

        Raises:
            ValueError: The association is absent or a path is unsafe.
            OSError: Either version no longer exists, cannot be read, or changes during reading.
            RuntimeError: The snapshot was created on a different operating system.
        """
        self._require_native_snapshot(snapshot)
        association = next((folder for folder in snapshot.directories if folder.folder_id == folder_id), None)
        if association is None:
            raise ValueError(f"Snapshot '{snapshot.id}' has no association '{folder_id}'.")
        parts = relative_path.split("/")
        if any(part in {"", ".", ".."} for part in parts) or "\\" in relative_path or "\x00" in relative_path or (os.name == "nt" and ":" in relative_path):
            raise ValueError(f"Expected a relative file path below the associated folder: {relative_path!r}.")
        captured, local = self._folder_paths(snapshot, catalogue_path, association)
        report_phase(SnapshotOperationPhase.READING)
        old_bytes = self._read_preview_file(captured.joinpath(*parts))
        new_bytes = self._read_preview_file(local.joinpath(*parts))
        if old_bytes is None or new_bytes is None:
            return SnapshotFileComparison(relative_path, SnapshotDiffStatus.TOO_LARGE)
        if old_bytes == new_bytes:
            return SnapshotFileComparison(relative_path, SnapshotDiffStatus.UNCHANGED)

        previous = self._decode_text(old_bytes)
        current = self._decode_text(new_bytes)
        if previous is None or current is None:
            return SnapshotFileComparison(relative_path, SnapshotDiffStatus.BINARY)

        old_lines, new_lines = previous.splitlines(), current.splitlines()
        if old_lines == new_lines:
            return SnapshotFileComparison(relative_path, SnapshotDiffStatus.ENCODING_ONLY)
        if max(len(old_lines), len(new_lines)) > _PREVIEW_FILE_LINES:
            return SnapshotFileComparison(relative_path, SnapshotDiffStatus.TOO_LARGE)

        matcher = SequenceMatcher(None, old_lines, new_lines, autojunk=False)
        rows = tuple(
            SnapshotTextDiffRow(old, new, tag != "equal")
            for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes()
            for old, new in zip_longest(old_lines[old_start:old_end], new_lines[new_start:new_end])
        )
        return SnapshotFileComparison(relative_path, SnapshotDiffStatus.TEXT, rows)

    @staticmethod
    def _require_native_snapshot(snapshot: Snapshot) -> None:
        """Ensure saved paths are meaningful on the system running the comparison.

        Args:
            snapshot (Snapshot): Snapshot whose originating operating system is checked.

        Returns:
            None: The snapshot originated on this operating system.

        Raises:
            RuntimeError: The originating operating system differs from the current one.
        """
        current_os = platform.system()
        if snapshot.os_created != current_os:
            raise RuntimeError(f"Cannot compare local folders: snapshot was created on {snapshot.os_created}, but current OS is {current_os}.")

    @staticmethod
    def _folder_paths(snapshot: Snapshot, catalogue_path: Path, association: SnapDirAssociation) -> tuple[Path, Path]:
        """Resolve the stored and local roots for a known association.

        Args:
            snapshot (Snapshot): Persisted snapshot owning the association.
            catalogue_path (Path): Root containing the catalogue entries.
            association (SnapDirAssociation): Association with a persisted physical storage name.

        Returns:
            tuple[Path, Path]: Safe captured and local roots, in that order.
        """
        local = Path(association.original_path)
        if not local.is_absolute():
            raise ValueError(f"Local folder '{local}' is not an absolute path.")
        assert_no_link_components(local)
        return get_snapshot_child_path(snapshot.folder_name, catalogue_path, association.directory_name), local

    def _compare_folder(self, folder_id: str, captured: Path, local: Path, preview_budget: int, include_text_previews: bool) -> tuple[SnapshotAssociationComparison, int]:
        """Classify byte-level changes and add bounded previews for modified files.

        Args:
            folder_id (str): Stable ID of the folder association.
            captured (Path): Stored tree.
            local (Path): Original local tree.
            preview_budget (int): Remaining text characters for the whole report.
            include_text_previews (bool): Whether the caller needs unified previews in this scan.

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
            if not include_text_previews:
                status, diff = SnapshotDiffStatus.NOT_REQUESTED, None
            elif max(old_size, new_size) > _PREVIEW_FILE_BYTES:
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

    def _read_text(self, path: Path, digest: str) -> str | None:
        """Decode a preview after checking that it matches the scanned file.

        Args:
            path (Path): Regular file previously observed in a tree scan.
            digest (str): SHA-256 digest of the scanned content.

        Returns:
            str | None: Decoded text, or None for binary or undecodable content.

        Raises:
            OSError: The file could not be read or changed since it was scanned.
        """
        contents = self._read_preview_file(path)
        if contents is None or hashlib.sha256(contents).hexdigest() != digest:
            raise OSError(f"File '{path}' changed during comparison.")
        return self._decode_text(contents)

    @staticmethod
    def _read_preview_file(path: Path) -> bytes | None:
        """Read a bounded amount from a checked regular file.

        Args:
            path (Path): File below a validated association root.

        Returns:
            bytes | None: Complete file bytes, or None if over the preview size limit.

        Raises:
            ValueError: The path is linked or is not a regular file.
            OSError: The file cannot be read or changes while it is being read.
        """
        assert_no_link_components(path)
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        with os.fdopen(AtomicFile.open_file(path, flags), "rb") as stream:
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                raise ValueError(f"File '{path}' is not a regular file.")
            if before.st_size > _PREVIEW_FILE_BYTES:
                return None
            contents = stream.read(_PREVIEW_FILE_BYTES + 1)
            after = os.fstat(stream.fileno())
            if (before.st_mtime_ns, before.st_size) != (after.st_mtime_ns, after.st_size) or len(contents) != after.st_size:
                raise OSError(f"File '{path}' changed during comparison.")
        return contents if len(contents) <= _PREVIEW_FILE_BYTES else None

    @staticmethod
    def _decode_text(contents: bytes) -> str | None:
        """Decode plain text using the same binary detection as snapshot search.

        Args:
            contents (bytes): Complete, size-bounded file bytes.

        Returns:
            str | None: Decoded text, or None when a text interpretation is unsafe.
        """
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
