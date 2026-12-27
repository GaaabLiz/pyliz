"""Persist identities of user originals retained after snapshot publication."""

from __future__ import annotations

import hashlib
import json
import stat
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pylizlib.core.os.filesystem.durability import rename_and_sync, sync_directory
from pylizlib.core.os.filesystem.entries import entry_exists, remove_entry
from pylizlib.core.os.filesystem.locking import FileLock
from pylizlib.core.os.filesystem.tree import iter_tree_entry_stats_strict
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.domain import SnapshotSettings
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.client_state import client_state_root, stable_identity
from pylizlib.core.os.snap.storage.paths import CATALOGUE_ID_FILENAME

RETAINED_ORIGINALS_FILENAME = ".pyliz_retained_originals.json"
RETAINED_ORIGINALS_FORMAT = "pyliz-retained-originals"
RETAINED_ORIGINALS_VERSION = 1
SHARED_RETAINED_ORIGINALS_FILENAME = ".pyliz_retained_originals_shared.json"


def shared_registry_path() -> Path:
    """Return the durable per-user index shared by all local catalogues."""
    return Path.home() / ".pylizlib" / SHARED_RETAINED_ORIGINALS_FILENAME


@dataclass(frozen=True)
class RetainedOriginal:
    """One displaced or rolled-back tree kept for manual review.

    Attributes:
        record_id (str): Stable identifier derived from the transaction and retained path.
        snapshot_id (str): Snapshot whose operation displaced the entry.
        operation_id (str): Persistent transaction workspace identifier.
        operation (str): Publication operation that retained the entry.
        original_path (Path): Destination path occupied before publication.
        retained_path (Path): Generated path containing the displaced entry.
        device (int): Device identity captured when registration succeeded.
        inode (int): Entry identity captured when registration succeeded.
        owner (str): Hashed client identity that created the local retained copy.
        entry_type (str): ``file`` or ``directory`` as observed without following links.
        created_at (str): UTC ISO timestamp for ordering and support diagnostics.
    """

    record_id: str
    snapshot_id: str
    operation_id: str
    operation: str
    original_path: Path
    retained_path: Path
    device: int
    inode: int
    owner: str
    entry_type: str
    created_at: str


class RetainedOriginalRegistry:
    """Record retained trees locally and index them for other local catalogues.

    The ownership registry lives with the catalogue's local state. A locked
    per-user index lets other catalogues omit the same copies from captures.
    Exact path and file identity checks prevent a user-created file that later
    reuses a generated name from being omitted.
    """

    def __init__(self, path_catalogue: Path, *, catalogue_path: Path | None = None):
        """Bind retained-original records to the supplied catalogue.

        Args:
            path_catalogue (Path): Local directory that owns the catalogue registry file.

        Returns:
            None: The registry path is captured without reading it.
        """
        self.path = Path(path_catalogue) / RETAINED_ORIGINALS_FILENAME
        self.catalogue_path = Path(catalogue_path or path_catalogue).resolve(strict=False)
        self.shared_path = shared_registry_path()

    @classmethod
    def for_catalogue(cls, path_catalogue: Path, settings: SnapshotSettings) -> RetainedOriginalRegistry:
        """Resolve the registry for the current client profile.

        Args:
            path_catalogue (Path): Catalogue owning snapshot operations.
            settings (SnapshotSettings): Settings supplying optional private client state.

        Returns:
            RetainedOriginalRegistry: Registry bound to this catalogue and client scope.

        Raises:
            ValueError: Client identity or state path is invalid or redirected.
        """
        state = client_state_root(path_catalogue, settings)
        if state is None:
            return cls(path_catalogue)
        canonical = stable_identity(path_catalogue.resolve() / CATALOGUE_ID_FILENAME)
        directory = state / "catalogues" / canonical
        if directory.resolve() != directory:
            raise ValueError("The retained-original registry directory cannot be redirected.")
        return cls(directory, catalogue_path=path_catalogue)

    def register_transaction(
        self,
        snapshot_id: str,
        operation_id: str,
        operation: str,
        entries: Iterable[Mapping[str, object]],
    ) -> None:
        """Register each still-present original retained by a committed transaction.

        Args:
            snapshot_id (str): Snapshot whose destination was published.
            operation_id (str): Transaction ID used to make retries idempotent.
            operation (str): Operation label stored for diagnostics.
            entries (Iterable[Mapping[str, object]]): Validated replacement entries from the persistent journal.

        Returns:
            None: Records are atomically persisted; absent originals need no record.

        Raises:
            OSError: A retained path cannot be inspected or the registry cannot be published.
            ValueError: Existing registry contents are malformed.
        """
        data = self._read()
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        owner = recovery_owner()
        records = {record["record_id"]: record for record in data["records"]}
        created_at = datetime.now(timezone.utc).isoformat()
        moved_roots: list[tuple[Path, Path]] = []
        for entry in entries:
            backup = entry.get("backup")
            destination = entry.get("destination")
            if entry.get("had_original") is not True or not isinstance(backup, str) or not isinstance(destination, str):
                continue
            retained_path = Path(backup).absolute()
            destination_path = Path(destination).absolute()
            try:
                info = retained_path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                entry_type = "directory"
            elif stat.S_ISREG(info.st_mode):
                entry_type = "file"
            else:
                continue
            moved_roots.append((destination_path, retained_path))
            identity_key = f"{operation_id}\0{retained_path.as_posix()}"
            record_id = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()
            record = {
                "record_id": record_id,
                "snapshot_id": snapshot_id,
                "operation_id": operation_id,
                "operation": operation,
                "original_path": Path(destination).absolute().as_posix(),
                "retained_path": retained_path.as_posix(),
                "device": info.st_dev,
                "inode": info.st_ino,
                "owner": owner,
                "entry_type": entry_type,
                "created_at": created_at,
                "catalogue_path": self.catalogue_path.as_posix(),
            }
            previous = records.get(record_id)
            if previous is not None:
                stable_fields = (
                    "snapshot_id",
                    "operation_id",
                    "operation",
                    "original_path",
                    "retained_path",
                    "device",
                    "inode",
                    "owner",
                    "entry_type",
                )
                if any(previous.get(key) != record[key] for key in stable_fields):
                    raise ValueError("Retained-original recovery record conflicts with its existing registry entry.")
                record["created_at"] = previous["created_at"]
            records[record_id] = record
        for old_root, new_root in moved_roots:
            self._rebase_record_paths(records.values(), old_root, new_root)
        self._rebase_shared_record_paths(moved_roots)
        data["records"] = list(records.values())
        self._merge_shared_records(data["records"])
        self._write(data)

    def _register_rollback_transaction(self, operation_id: str, operation: str, entries: list[dict]) -> None:
        """Register staged trees parked after rollback for manual recovery.

        Args:
            operation_id (str): Transaction workspace identifier used for idempotent records.
            operation (str): Operation label stored for diagnostics.
            entries (list[dict]): Validated replacement entries whose staged trees now occupy their backup paths.

        Returns:
            None: Every present rollback copy is atomically registered by exact path and identity.

        Raises:
            OSError: A retained path cannot be inspected or the registry cannot be published.
            ValueError: Existing registry contents or an entry is malformed.
        """
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        data = self._read()
        owner = recovery_owner()
        records = {record["record_id"]: record for record in data["records"]}
        created_at = datetime.now(timezone.utc).isoformat()
        for entry in entries:
            if not isinstance(entry, dict):
                raise ValueError("Rollback recovery entry must be an object.")
            snapshot_id = entry.get("folder_id")
            destination = entry.get("destination")
            retained_value = entry.get("backup")
            if not isinstance(snapshot_id, str) or not snapshot_id or not isinstance(destination, str) or not isinstance(retained_value, str):
                raise ValueError("Rollback recovery entry has invalid paths or identity.")
            retained_path = Path(retained_value).absolute()
            try:
                info = retained_path.lstat()
            except FileNotFoundError:
                continue
            if stat.S_ISDIR(info.st_mode):
                entry_type = "directory"
            elif stat.S_ISREG(info.st_mode):
                entry_type = "file"
            else:
                raise ValueError(f"Unsupported rollback recovery entry: {retained_path}")
            identity_key = f"{operation_id}\0{retained_path.as_posix()}"
            record_id = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()
            record = {
                "record_id": record_id,
                "snapshot_id": snapshot_id,
                "operation_id": operation_id,
                "operation": operation,
                "original_path": Path(destination).absolute().as_posix(),
                "retained_path": retained_path.as_posix(),
                "device": info.st_dev,
                "inode": info.st_ino,
                "owner": owner,
                "entry_type": entry_type,
                "created_at": created_at,
                "catalogue_path": self.catalogue_path.as_posix(),
            }
            previous = records.get(record_id)
            if previous is not None:
                stable_fields = (
                    "snapshot_id",
                    "operation_id",
                    "operation",
                    "original_path",
                    "retained_path",
                    "device",
                    "inode",
                    "owner",
                    "entry_type",
                )
                if any(previous.get(key) != record[key] for key in stable_fields):
                    raise ValueError("Rollback recovery record conflicts with its existing registry entry.")
                record["created_at"] = previous["created_at"]
            records[record_id] = record
        data["records"] = list(records.values())
        self._merge_shared_records(data["records"])
        self._write(data)

    def active_records(self) -> tuple[RetainedOriginal, ...]:
        """Return owned retained records whose exact filesystem identity still matches.

        Returns:
            tuple[RetainedOriginal, ...]: Valid, locally owned retained copies available for review or deletion.

        Raises:
            OSError: A path inspection failed for a reason other than absence.
            ValueError: The persisted registry is malformed.
        """
        active = []
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        owner = recovery_owner()
        local_records = self._read()["records"]
        self._merge_shared_records(local_records)
        shared_records = [record for record in self._read_shared()["records"] if record.get("catalogue_path") == self.catalogue_path.as_posix()]
        candidates = {record["record_id"]: record for record in (*local_records, *shared_records)}
        for record in candidates.values():
            if record["owner"] != owner:
                continue
            candidate_paths = [Path(record["retained_path"])]
            if isinstance(record.get("deletion_path"), str):
                candidate_paths.append(Path(record["deletion_path"]))
            path = next(
                (candidate for candidate in candidate_paths if self._matches_record(candidate, record)),
                None,
            )
            if path is not None:
                active.append(
                    RetainedOriginal(
                        record["record_id"],
                        record["snapshot_id"],
                        record["operation_id"],
                        record["operation"],
                        Path(record["original_path"]),
                        path,
                        record["device"],
                        record["inode"],
                        record["owner"],
                        record["entry_type"],
                        record["created_at"],
                    )
                )
        return tuple(active)

    def active_paths(self) -> tuple[Path, ...]:
        """Return exact active paths for source exclusion and compatibility.

        Returns:
            tuple[Path, ...]: Retained paths whose recorded filesystem identity still matches.
        """
        return tuple(record.retained_path for record in self.active_records())

    def _nested_record_ids(self, path: Path, selected_id: str) -> tuple[str, ...]:
        """Find other retained records whose exact identities live inside a tree."""
        try:
            info = path.lstat()
        except FileNotFoundError:
            return ()
        if not stat.S_ISDIR(info.st_mode):
            return ()
        assert_no_link_components(path)

        catalogue_id = self.catalogue_path.as_posix()
        selected_key = (catalogue_id, selected_id)
        tracked = {}
        registry_sources = (
            (self._read()["records"], catalogue_id),
            (self._read_shared()["records"], ""),
        )
        for records, default_catalogue in registry_sources:
            for record in records:
                record_id = record["record_id"]
                record_catalogue = record.get("catalogue_path", default_catalogue)
                if (record_catalogue, record_id) == selected_key:
                    continue
                identity = (record["device"], record["inode"])
                tracked.setdefault(identity, set()).add(record_id)

        if not tracked:
            return ()
        nested = set()
        for _entry, metadata in iter_tree_entry_stats_strict(path):
            nested.update(tracked.get((metadata.st_dev, metadata.st_ino), ()))
        return tuple(sorted(nested))

    def delete(self, record_id: str) -> None:
        """Delete one explicitly selected retained copy after identity verification.

        The deletion intent and unique same-directory tombstone path are written
        before the rename. A retry can finish an interrupted directory removal
        without losing the registry reference or touching a reused user path.

        Args:
            record_id (str): Stable identifier of the exact record to remove.

        Returns:
            None: After the selected copy and its registry entry are removed.

        Raises:
            KeyError: The record does not exist.
            OSError: A filesystem or registry update fails.
            ValueError: The owner or filesystem identity does not match the record.
        """
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        data = self._read()
        record = next(
            (item for item in data["records"] if item["record_id"] == record_id),
            None,
        )
        if record is None:
            record = next(
                (item for item in self._read_shared()["records"] if item["record_id"] == record_id and item.get("catalogue_path") == self.catalogue_path.as_posix()),
                None,
            )
            if record is not None:
                data["records"].append(record)
        if record is None:
            raise KeyError(record_id)
        if record["owner"] != recovery_owner():
            raise ValueError("The retained original belongs to another client.")
        self._merge_shared_records([record])

        retained = Path(record["retained_path"])
        deletion_value = record.get("deletion_path")
        if deletion_value is None:
            if not self._matches_record(retained, record):
                raise ValueError("The retained original is missing or changed identity before deletion.")
            nested = self._nested_record_ids(retained, record_id)
            if nested:
                raise ValueError(f"The retained original contains separately registered retained originals: {', '.join(nested)}")
            deletion = retained.with_name(f".pyliz-delete-{uuid4().hex}")
            if entry_exists(deletion):
                raise FileExistsError(deletion)
            record["deletion_path"] = deletion.as_posix()
            self._write(data)
            self._merge_shared_records([record])
        else:
            if not isinstance(deletion_value, str) or not Path(deletion_value).is_absolute():
                raise ValueError("The retained-original deletion path is invalid.")
            deletion = Path(deletion_value)
            if deletion.parent != retained.parent or not deletion.name.startswith(".pyliz-delete-"):
                raise ValueError("The retained-original deletion path is outside its original parent.")

        if entry_exists(deletion):
            if not self._matches_record(deletion, record):
                raise ValueError("The retained-original deletion path changed identity.")
            if self._matches_record(retained, record):
                raise ValueError("The retained original exists at both paths; review it manually.")
        elif self._matches_record(retained, record):
            assert_no_link_components(retained)
            rename_and_sync(retained, deletion, exclusive=True)
            if not self._matches_record(deletion, record):
                if not entry_exists(retained):
                    rename_and_sync(deletion, retained, exclusive=True)
                raise ValueError("The retained original changed identity while moving to deletion staging.")
        elif deletion_value is not None:
            # The tombstone and retained path are both absent after a removal
            # that completed before the registry update; finish that update.
            data["records"].remove(record)
            self._write(data)
            self._remove_shared_record(record_id)
            return
        else:
            raise ValueError("The retained original is missing or changed identity before deletion.")

        nested = self._nested_record_ids(deletion, record_id)
        if nested:
            raise ValueError(f"The retained original contains separately registered retained originals: {', '.join(nested)}")
        assert_no_link_components(deletion)
        remove_entry(deletion)
        sync_directory(deletion.parent)
        data["records"].remove(record)
        self._write(data)
        self._remove_shared_record(record_id)

    @staticmethod
    def _matches_record(path: Path, record: dict) -> bool:
        """Verify one retained or deletion-staging path without following links.

        Args:
            path (Path): Candidate path inspected with ``lstat``.
            record (dict): Persisted identity and expected entry type.

        Returns:
            bool: Whether the candidate has the recorded device, inode and entry type.
        """
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        expected_type = stat.S_IFDIR if record["entry_type"] == "directory" else stat.S_IFREG
        return info.st_dev == record["device"] and info.st_ino == record["inode"] and stat.S_IFMT(info.st_mode) == expected_type

    def _rebase_record_paths(self, records, old_root: Path, new_root: Path) -> bool:
        """Update retained paths carried inside a directory moved by a committed replacement.

        Args:
            records (Iterable[dict]): Registry entries whose retained resources may have moved with a parent.
            old_root (Path): Former destination that was moved to ``new_root``.
            new_root (Path): Verified backup location containing the displaced destination.

        Returns:
            bool: Whether any registry path was updated after its stored filesystem identity matched.
        """
        old_root = Path(old_root).absolute()
        new_root = Path(new_root).absolute()
        changed = False
        for record in records:
            if not isinstance(record, dict):
                continue
            for field in ("retained_path", "deletion_path"):
                value = record.get(field)
                if not isinstance(value, str):
                    continue
                old_path = Path(value).absolute()
                if old_path != old_root and not old_path.is_relative_to(old_root):
                    continue
                candidate = new_root / old_path.relative_to(old_root)
                try:
                    assert_no_link_components(candidate)
                except (OSError, ValueError):
                    continue
                if self._matches_record(candidate, record):
                    record[field] = candidate.as_posix()
                    changed = True
        return changed

    def _rebase_shared_record_paths(self, moved_roots: list[tuple[Path, Path]]) -> None:
        """Atomically rebase shared records for retained entries moved by another catalogue.

        Args:
            moved_roots (list[tuple[Path, Path]]): Former destinations and verified retained locations.

        Returns:
            None: The shared index is updated only when a candidate path matches its recorded identity.
        """
        if not moved_roots:
            return
        self.shared_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        assert_no_link_components(self.shared_path.parent)
        with FileLock(self._shared_lock_path()):
            data = self._read_document(self.shared_path)
            changed = False
            for old_root, new_root in moved_roots:
                changed = self._rebase_record_paths(data["records"], old_root, new_root) or changed
            if changed:
                self._write_document(self.shared_path, data)

    def paths_below(self, roots: tuple[Path, ...]) -> tuple[Path, ...]:
        """Select active retained entries nested below any supplied source root.

        Args:
            roots (tuple[Path, ...]): Live source roots whose descendants will be traversed.

        Returns:
            tuple[Path, ...]: Exact generated paths below those roots, excluding the roots themselves.
        """
        normalized_roots = tuple(Path(root).absolute() for root in roots)
        local_records = self._read()["records"]
        self._merge_shared_records(local_records)
        records = {(record.get("catalogue_path", self.catalogue_path.as_posix()), record["record_id"]): record for record in local_records}
        records.update({(record.get("catalogue_path", ""), record["record_id"]): record for record in self._read_shared()["records"]})
        paths = list(self._active_paths(records.values()))
        paths.extend(
            (
                self.path,
                self.shared_path.parent,
                self.shared_path,
                self._shared_lock_path(),
            )
        )
        return tuple(dict.fromkeys(path for path in paths if any(path != root and path.is_relative_to(root) for root in normalized_roots)))

    def _active_paths(self, records) -> tuple[Path, ...]:
        """Return only same-machine registry paths whose identity remains exact."""
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        owner = recovery_owner()
        active = []
        for record in records:
            if record.get("owner") != owner:
                continue
            candidates = [Path(record["retained_path"])]
            deletion = record.get("deletion_path")
            if isinstance(deletion, str):
                candidates.append(Path(deletion))
            path = next(
                (candidate for candidate in candidates if self._matches_record(candidate, record)),
                None,
            )
            if path is not None:
                active.append(path)
        return tuple(dict.fromkeys(active))

    def _shared_lock_path(self) -> Path:
        """Return the stable sidecar used to serialize shared-index updates."""
        return self.shared_path.with_name(f"{self.shared_path.name}.lock")

    def _read_shared(self) -> dict:
        """Read the shared index while excluding concurrent catalogue writers."""
        self.shared_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        assert_no_link_components(self.shared_path.parent)
        with FileLock(self._shared_lock_path()):
            return self._read_document(self.shared_path)

    def _merge_shared_records(self, records: list[dict]) -> None:
        """Publish local ownership records to the cross-catalogue exclusion index."""
        if not records:
            return
        self.shared_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        assert_no_link_components(self.shared_path.parent)
        with FileLock(self._shared_lock_path()):
            data = self._read_document(self.shared_path)
            by_id = {(record.get("catalogue_path", ""), record["record_id"]): record for record in data["records"]}
            for record in records:
                record.setdefault("catalogue_path", self.catalogue_path.as_posix())
                key = (record["catalogue_path"], record["record_id"])
                existing = by_id.get(key)
                if existing is None:
                    data["records"].append(dict(record))
                    by_id[key] = data["records"][-1]
                    continue
                stable_fields = (
                    "snapshot_id",
                    "operation_id",
                    "operation",
                    "original_path",
                    "device",
                    "inode",
                    "owner",
                    "entry_type",
                    "catalogue_path",
                )
                if any(existing.get(key) != record.get(key) for key in stable_fields):
                    raise ValueError("Shared retained-original record conflicts with its existing entry.")
                for field in ("retained_path", "deletion_path"):
                    existing_path = existing.get(field)
                    incoming_path = record.get(field)
                    if existing_path == incoming_path:
                        continue
                    existing_matches = isinstance(existing_path, str) and self._matches_record(Path(existing_path), existing)
                    incoming_matches = isinstance(incoming_path, str) and self._matches_record(Path(incoming_path), record)
                    if incoming_matches and not existing_matches:
                        existing[field] = incoming_path
                    elif existing_matches and not incoming_matches:
                        record[field] = existing_path
                    elif existing_matches and incoming_matches:
                        # The shared entry is canonical when both names still identify the same retained inode.
                        record[field] = existing_path
                    else:
                        # Keep a stale reference available for explicit repair; it must not block other records.
                        record[field] = existing_path
                if "deletion_path" in record:
                    existing["deletion_path"] = record["deletion_path"]
            self._write_document(self.shared_path, data)

    def _remove_shared_record(self, record_id: str) -> None:
        """Remove only this catalogue's shared index record after physical deletion."""
        self.shared_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        assert_no_link_components(self.shared_path.parent)
        with FileLock(self._shared_lock_path()):
            data = self._read_document(self.shared_path)
            data["records"] = [record for record in data["records"] if not (record["record_id"] == record_id and record.get("catalogue_path") == self.catalogue_path.as_posix())]
            self._write_document(self.shared_path, data)

    def _read(self) -> dict:
        """Read and validate the versioned registry document.

        Returns:
            dict: Registry envelope with its validated records.

        Raises:
            OSError: The registry cannot be read.
            ValueError: The registry version or a record field is invalid.
        """
        return self._read_document(self.path)

    @staticmethod
    def _read_document(path: Path) -> dict:
        """Read and validate one registry document, treating absence as empty.

        Args:
            path (Path): Exact local or shared registry file.

        Returns:
            dict: Validated versioned registry envelope.

        Raises:
            OSError: The registry cannot be read safely.
            ValueError: The registry schema or one of its records is invalid.
        """
        assert_no_link_components(path)
        try:
            raw = SnapshotSerializer.read_text(path)
        except FileNotFoundError:
            return {"format": RETAINED_ORIGINALS_FORMAT, "version": RETAINED_ORIGINALS_VERSION, "records": []}
        data = json.loads(raw)
        if (
            not isinstance(data, dict)
            or data.get("format") != RETAINED_ORIGINALS_FORMAT
            or type(data.get("version")) is not int
            or data["version"] != RETAINED_ORIGINALS_VERSION
            or not isinstance(data.get("records"), list)
        ):
            raise ValueError(f"Retained-original registry '{path}' has an invalid format.")
        seen = set()
        for record in data["records"]:
            if not isinstance(record, dict):
                raise ValueError(f"Retained-original registry '{path}' contains an invalid entry.")
            required_strings = ("record_id", "snapshot_id", "operation_id", "operation", "original_path", "retained_path", "owner", "entry_type", "created_at")
            if any(not isinstance(record.get(key), str) or not record[key] for key in required_strings):
                raise ValueError(f"Retained-original registry '{path}' contains an invalid entry.")
            if record["entry_type"] not in {"file", "directory"} or type(record.get("device")) is not int or type(record.get("inode")) is not int:
                raise ValueError(f"Retained-original registry '{path}' contains an invalid entry identity.")
            if not Path(record["original_path"]).is_absolute() or not Path(record["retained_path"]).is_absolute():
                raise ValueError(f"Retained-original registry '{path}' contains a relative path.")
            catalogue_path = record.get("catalogue_path")
            if catalogue_path is not None and (not isinstance(catalogue_path, str) or not Path(catalogue_path).is_absolute()):
                raise ValueError(f"Retained-original registry '{path}' contains an invalid catalogue path.")
            deletion_path = record.get("deletion_path")
            if deletion_path is not None and (
                not isinstance(deletion_path, str)
                or not Path(deletion_path).is_absolute()
                or Path(deletion_path).parent != Path(record["retained_path"]).parent
                or not Path(deletion_path).name.startswith(".pyliz-delete-")
            ):
                raise ValueError(f"Retained-original registry '{path}' contains an invalid deletion path.")
            identity = (record.get("catalogue_path", ""), record["record_id"])
            if identity in seen:
                raise ValueError(f"Retained-original registry '{path}' contains duplicate records.")
            seen.add(identity)
        return data

    def _write(self, data: dict) -> None:
        """Publish the complete registry atomically.

        Args:
            data (dict): Validated registry document to encode.

        Returns:
            None: The updated registry was published.
        """
        self._write_document(self.path, data)

    @staticmethod
    def _write_document(path: Path, data: dict) -> None:
        """Atomically publish a registry document in its existing private scope.

        Args:
            path (Path): Exact local or shared registry file.
            data (dict): Complete versioned registry envelope to persist.

        Returns:
            None: After the atomic file publication completes.

        Raises:
            OSError: The parent directory or atomic write is unavailable.
            ValueError: The path is redirected through a link component.
        """
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        assert_no_link_components(path.parent)
        SnapshotSerializer.write_text(path, json.dumps(data, ensure_ascii=False, indent=2))
