"""Integrity manifests for snapshot directory contents."""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import TypeAlias

from pylizlib.core.os.filesystem.fingerprints import fingerprint_tree

ManifestEntry: TypeAlias = dict[str, str | int | None]
IntegrityManifest: TypeAlias = dict[str, ManifestEntry]
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


class SnapshotIntegrityError(RuntimeError):
    """Raised when stored snapshot content cannot be confirmed against its manifest."""


def build_integrity_manifest(
    root: Path,
    *,
    progress_callback: Callable[[int], None] | None = None,
) -> IntegrityManifest:
    """Measure a completed stored tree using the shared strict SHA-256 scanner.

    Args:
        root (Path): Real association directory whose files and empty directories must be described.
        progress_callback (Callable[[int], None] | None): Optional observer receiving cumulative bytes hashed during
            the scan, including a final notification for empty trees. Observer exceptions propagate.

    Returns:
        IntegrityManifest: Relative path/type/byte-size/hash records, including the dot-root directory. This
            describes observed bytes; it does not freeze the tree against external writers.

    Raises:
        ValueError: A symlink, junction or special entry is encountered.
        OSError: The tree or a file cannot be read completely.
    """
    return {
        relative: {"type": "directory" if digest == "directory" else "file", "size": size, "sha256": None if digest == "directory" else digest}
        for relative, (digest, size) in fingerprint_tree(root, progress_callback=progress_callback).items()
    }


def validate_integrity_manifest(manifest: IntegrityManifest | None) -> None:
    """Validate a serialized tree manifest and all of its relative paths.

    Args:
        manifest (IntegrityManifest | None): Stored integrity mapping to validate; None denotes unverified legacy
            content and is accepted.

    Returns:
        None: No return value.

    Raises:
        TypeError: An argument or mutable model field has a type rejected by this contract.
        ValueError: A value, path, resource limit or metadata field violates the validation rules described above.

    Notes:
        None denotes legacy unverified content. Otherwise paths are relative POSIX spellings, entries describe
        file/directory type and non-negative integer byte size, file hashes are lowercase SHA-256, and the
        required dot-root entry describes an empty-hash directory. Unknown per-entry fields are not normalized
        away.
    """
    if manifest is None:
        return
    if not isinstance(manifest, dict):
        raise TypeError("Snapshot integrity manifest must be an object or None.")

    for relative_path, entry in manifest.items():
        if not isinstance(relative_path, str) or not relative_path or "\\" in relative_path or "\x00" in relative_path:
            raise ValueError("Snapshot manifest paths must be non-empty POSIX relative paths.")
        path = PurePosixPath(relative_path)
        if path.is_absolute() or any(part in {"", ".."} for part in path.parts):
            raise ValueError(f"Snapshot manifest path escapes its directory: {relative_path!r}.")
        if relative_path != "." and path.as_posix() != relative_path:
            raise ValueError(f"Snapshot manifest path is not normalized: {relative_path!r}.")
        if not isinstance(entry, dict) or set(entry) != {"type", "size", "sha256"}:
            raise ValueError(f"Invalid manifest entry for {relative_path!r}.")
        entry_type = entry["type"]
        size = entry["size"]
        digest = entry["sha256"]
        if entry_type not in {"file", "directory"}:
            raise ValueError(f"Invalid manifest entry type for {relative_path!r}.")
        if type(size) is not int or size < 0:
            raise ValueError(f"Invalid manifest size for {relative_path!r}.")
        if entry_type == "directory":
            if size != 0 or digest is not None:
                raise ValueError(f"Directory manifest entries must have size 0 and no hash: {relative_path!r}.")
        elif not isinstance(digest, str) or not _SHA256_PATTERN.fullmatch(digest):
            raise ValueError(f"Invalid SHA-256 hash for {relative_path!r}.")

    root = manifest.get(".")
    if root != {"type": "directory", "size": 0, "sha256": None}:
        raise ValueError("Snapshot integrity manifest must contain a root directory entry.")


def integrity_manifest_size_mb(manifest: IntegrityManifest) -> float:
    """Return the captured file-content size in MiB from a validated manifest.

    Args:
        manifest (IntegrityManifest): Complete captured integrity mapping, including the dot-root directory entry;
            this operation requires a manifest rather than None.

    Returns:
        float: Sum of captured file byte sizes divided by 1024**2; directory entries contribute zero.
    """
    validate_integrity_manifest(manifest)
    total_bytes = sum(entry["size"] for entry in manifest.values() if entry["type"] == "file")
    return total_bytes / (1024 * 1024)


def assert_manifest_matches(expected: IntegrityManifest, observed: IntegrityManifest) -> None:
    """Raise a useful error if expected and copied tree entries differ.

    Args:
        expected (IntegrityManifest): Expected manifest or stat identity, according to the annotated contract.
        observed (IntegrityManifest): Observed integrity mapping or entry identity to compare with the expected
            value.

    Returns:
        None: No return value.

    Raises:
        SnapshotIntegrityError: Captured and expected content differ in paths, entry types, sizes or SHA-256
            values.
    """
    validate_integrity_manifest(expected)
    validate_integrity_manifest(observed)
    if expected == observed:
        return

    missing = sorted(expected.keys() - observed.keys())
    unexpected = sorted(observed.keys() - expected.keys())
    changed = sorted(path for path in expected.keys() & observed.keys() if expected[path] != observed[path])
    details = []
    if missing:
        details.append(f"missing: {', '.join(missing[:5])}")
    if unexpected:
        details.append(f"unexpected: {', '.join(unexpected[:5])}")
    if changed:
        details.append(f"changed: {', '.join(changed[:5])}")
    raise SnapshotIntegrityError("Snapshot content does not match its integrity manifest (" + "; ".join(details) + ").")
