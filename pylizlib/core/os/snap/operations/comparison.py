"""Read captured and live snapshot folders and assemble differences for clients."""

import hashlib
import os
import platform
import stat
from difflib import SequenceMatcher, unified_diff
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


class SnapshotComparisonService:
    """Compare one snapshot under its catalogue's read lease."""

    def compare(self, snapshot: Snapshot, catalogue_path: Path, *, include_text_previews: bool = True, paths: dict[str, Path] | None = None) -> SnapshotComparisonReport:
        """Compare every captured association against the current local directory.

        Args:
            snapshot (Snapshot): Persisted snapshot loaded by the catalogue.
            catalogue_path (Path): Root containing the captured association trees.
            include_text_previews (bool): Generate unified previews in the folder report.
            paths (dict[str, Path] | None): Current client's folder destinations; None uses saved origin paths.

        Returns:
            SnapshotComparisonReport: Deterministically ordered changes or scan errors for each folder.

        Raises:
            RuntimeError: The snapshot was created on a different operating system.
        """
        if paths is None:
            self._require_native_snapshot(snapshot)

        report_phase(SnapshotOperationPhase.READING)
        results = []
        for index, association in enumerate(snapshot.directories, 1):
            local = Path(association.original_path) if paths is None else paths[association.folder_id]
            report_detail(str(local))
            try:
                captured, local = self._folder_paths(snapshot, catalogue_path, association, paths=paths)
                changes = self._compare_folder(association.folder_id, captured, local, include_text_previews)
            except (OSError, ValueError) as error:
                changes = SnapshotAssociationComparison(association.folder_id, local, error=str(error) or type(error).__name__)
            results.append(changes)
            report_progress(index * 100 // len(snapshot.directories))
        return SnapshotComparisonReport(snapshot.id, snapshot.name, tuple(results))

    def compare_file(self, snapshot: Snapshot, catalogue_path: Path, folder_id: str, relative_path: str, *, paths: dict[str, Path] | None = None) -> SnapshotFileComparison:
        """Load both versions of one file for a read-only side-by-side view.

        Args:
            snapshot (Snapshot): Persisted snapshot loaded by the catalogue.
            catalogue_path (Path): Root containing the captured association trees.
            folder_id (str): Stable identifier of the associated folder.
            relative_path (str): POSIX relative path below the associated folder.
            paths (dict[str, Path] | None): Current client's folder destinations; None uses the saved origin path.

        Returns:
            SnapshotFileComparison: Full aligned lines for text, or a status explaining their absence.

        Raises:
            ValueError: The association is absent or a path is unsafe.
            OSError: Either version no longer exists, cannot be read, or changes during reading.
            RuntimeError: The snapshot was created on a different operating system.
        """
        if paths is None:
            self._require_native_snapshot(snapshot)
        association = next((folder for folder in snapshot.directories if folder.folder_id == folder_id), None)
        if association is None:
            raise ValueError(f"Snapshot '{snapshot.id}' has no association '{folder_id}'.")
        parts = relative_path.split("/")
        if any(part in {"", ".", ".."} for part in parts) or "\\" in relative_path or "\x00" in relative_path or (os.name == "nt" and ":" in relative_path):
            raise ValueError(f"Expected a relative file path below the associated folder: {relative_path!r}.")
        captured, local = self._folder_paths(snapshot, catalogue_path, association, paths=paths)
        report_phase(SnapshotOperationPhase.READING)
        old_digest, previous = self._read_text_version(captured.joinpath(*parts))
        new_digest, current = self._read_text_version(local.joinpath(*parts))
        if old_digest == new_digest:
            return SnapshotFileComparison(relative_path, SnapshotDiffStatus.UNCHANGED)
        if previous is None or current is None:
            return SnapshotFileComparison(relative_path, SnapshotDiffStatus.BINARY)

        old_lines, new_lines = previous.splitlines(), current.splitlines()
        del previous, current
        if old_lines == new_lines:
            return SnapshotFileComparison(relative_path, SnapshotDiffStatus.ENCODING_ONLY)

        matcher = SequenceMatcher(None, old_lines, new_lines)
        rows = tuple(
            SnapshotTextDiffRow(
                old_lines[old_start + offset] if old_start + offset < old_end else None,
                new_lines[new_start + offset] if new_start + offset < new_end else None,
                tag != "equal",
            )
            for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes()
            for offset in range(max(old_end - old_start, new_end - new_start))
        )
        del matcher, old_lines, new_lines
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
    def _folder_paths(snapshot: Snapshot, catalogue_path: Path, association: SnapDirAssociation, *, paths: dict[str, Path] | None = None) -> tuple[Path, Path]:
        """Resolve the stored and local roots for a known association.

        Args:
            snapshot (Snapshot): Persisted snapshot owning the association.
            catalogue_path (Path): Root containing the catalogue entries.
            association (SnapDirAssociation): Association with a persisted physical storage name.
            paths (dict[str, Path] | None): Current client's destinations keyed by folder ID, or None for origin paths.

        Returns:
            tuple[Path, Path]: Safe captured and local roots, in that order.
        """
        local = Path(association.original_path) if paths is None else paths[association.folder_id]
        if not local.is_absolute():
            raise ValueError(f"Local folder '{local}' is not an absolute path.")
        assert_no_link_components(local)
        return get_snapshot_child_path(snapshot.folder_name, catalogue_path, association.directory_name), local

    def _compare_folder(self, folder_id: str, captured: Path, local: Path, include_text_previews: bool) -> SnapshotAssociationComparison:
        """Classify byte-level changes and optionally add complete text diffs.

        Args:
            folder_id (str): Stable ID of the folder association.
            captured (Path): Stored tree.
            local (Path): Original local tree.
            include_text_previews (bool): Whether the caller needs unified previews in this scan.

        Returns:
            SnapshotAssociationComparison: This folder's file changes.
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
            else:
                status, diff = self._text_diff(captured / path, local / path, old_digest, new_digest)
            modified.append(SnapshotModifiedFile(path, old_size, new_size, status, diff))
        return SnapshotAssociationComparison(folder_id, local, added, tuple(modified), removed)

    def _text_diff(self, captured: Path, local: Path, captured_digest: str, local_digest: str) -> tuple[SnapshotDiffStatus, str | None]:
        """Generate an archived-to-local unified diff for two text files.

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
        del previous, current
        diff = unified_diff(old_lines, new_lines, fromfile="snapshot", tofile="local")
        text_diff = "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)
        del diff, old_lines, new_lines
        return SnapshotDiffStatus.TEXT, text_diff

    def _read_text_version(self, path: Path) -> tuple[str, str | None]:
        """Read and decode one complete regular file, returning its byte digest.

        The byte buffer is local to this method and is released before the other
        version is read. Callers retain only the digest and decoded text.

        Args:
            path (Path): A regular file below a validated association root.

        Returns:
            tuple[str, str | None]: SHA-256 digest and decoded text, or None for binary data.
        """
        contents = self._read_comparison_file(path)
        return hashlib.sha256(contents).hexdigest(), self._decode_text(contents)

    def _read_text(self, path: Path, digest: str) -> str | None:
        """Decode a diff input after checking that it matches the scanned file.

        Args:
            path (Path): Regular file previously observed in a tree scan.
            digest (str): SHA-256 digest of the scanned content.

        Returns:
            str | None: Decoded text, or None for binary or undecodable content.

        Raises:
            OSError: The file could not be read or changed since it was scanned.
        """
        contents = self._read_comparison_file(path)
        if hashlib.sha256(contents).hexdigest() != digest:
            raise OSError(f"File '{path}' changed during comparison.")
        return self._decode_text(contents)

    @staticmethod
    def _read_comparison_file(path: Path) -> bytes:
        """Read a complete checked regular file without following links.

        Args:
            path (Path): File below a validated association root.

        Returns:
            bytes: Complete file contents.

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
            contents = stream.read()
            after = os.fstat(stream.fileno())
            before_state = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
            after_state = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
            if before_state != after_state or len(contents) != after.st_size:
                raise OSError(f"File '{path}' changed during comparison.")
        return contents

    @staticmethod
    def _decode_text(contents: bytes) -> str | None:
        """Decode plain text using the same binary detection as snapshot search.

        Args:
            contents (bytes): Complete file bytes.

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
