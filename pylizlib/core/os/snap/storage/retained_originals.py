"""Persist identities of user originals retained after snapshot publication."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from pylizlib.core.os.filesystem.birthtime import birthtime_ns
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
    """Locate the durable per-user index shared by all local catalogues.

    Returns:
        Path: Shared index path in the current user's home directory.
    """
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
        status (str): Current state: valid, delete_pending, missing, unavailable, identity_changed, conflict or
            forget_pending.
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
    status: str = "valid"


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
            catalogue_path (Path | None): Catalogue root when the registry lives in private client state.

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
                "birthtime_ns": birthtime_ns(retained_path, info),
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
                record["birthtime_ns"] = previous.get("birthtime_ns")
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
                "birthtime_ns": birthtime_ns(retained_path, info),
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
                record["birthtime_ns"] = previous.get("birthtime_ns")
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
        return tuple(record for record in self.inspect_records() if record.status in {"valid", "delete_pending"})

    def inspect_records(self) -> tuple[RetainedOriginal, ...]:
        """Return every owned record with its current identity status.

        The status is recomputed from the filesystem on each call. Missing or
        replaced paths stay visible here so callers can offer a reference-only
        removal action without mistaking another entry for a retained copy.

        Returns:
            tuple[RetainedOriginal, ...]: All records for this catalogue and client, including stale references.

        Raises:
            OSError: A registry cannot be read or an unexpected filesystem access error occurs.
            ValueError: A registry document or record is malformed.
        """
        active = []
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        owner = recovery_owner()
        local_records = self._read()["records"]
        self._merge_shared_records(local_records)
        shared_records = [record for record in self._read_shared()["records"] if record.get("catalogue_path") == self.catalogue_path.as_posix()]
        shared_by_id = {record["record_id"]: record for record in shared_records}
        candidates = {record["record_id"]: record for record in (*local_records, *shared_records)}
        for record in candidates.values():
            if record["owner"] != owner:
                continue
            shared = shared_by_id.get(record["record_id"])
            status, path = self._record_status(record, forget_pending=shared is not None and shared.get("forget_pending") is True)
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
                    status,
                )
            )
        return tuple(active)

    def _record_status(self, record: dict, *, forget_pending: bool = False) -> tuple[str, Path]:
        """Classify one persisted record and select its verified path when available.

        Args:
            record (dict): Validated retained-original registry entry.
            forget_pending (bool): Whether the shared registry has a durable reference-removal intent.

        Returns:
            tuple[str, Path]: Status and a verified retained or deletion-staging path when one exists.
        """
        retained = Path(record["retained_path"])
        if forget_pending:
            return "forget_pending", retained

        retained_status = self._path_status(retained, record)
        deletion_value = record.get("deletion_path")
        if not isinstance(deletion_value, str):
            return retained_status, retained

        deletion = Path(deletion_value)
        deletion_status = self._path_status(deletion, record)
        if deletion_status == "valid":
            if retained_status == "valid":
                return "conflict", retained
            return "delete_pending", deletion
        if deletion_status != "missing":
            return deletion_status, retained
        return retained_status, retained

    @staticmethod
    def _path_status(path: Path, record: dict) -> str:
        """Check a candidate path without following its final entry or parent links.

        Args:
            path (Path): Persisted retained or deletion-staging path.
            record (dict): Expected device, inode and entry type.

        Returns:
            str: valid, missing, unavailable or identity_changed.
        """
        try:
            assert_no_link_components(path)
            info = path.lstat()
        except FileNotFoundError:
            return "missing"
        except ValueError:
            return "identity_changed"
        except OSError:
            return "unavailable"
        if RetainedOriginalRegistry._matches_identity(path, info, record):
            return "valid"
        return "identity_changed"

    def active_paths(self) -> tuple[Path, ...]:
        """Return exact active paths for source exclusion and compatibility.

        Returns:
            tuple[Path, ...]: Retained paths whose recorded filesystem identity still matches.
        """
        return tuple(record.retained_path for record in self.active_records())

    def nested_record_ids(self, path: Path, *, selected_id: str | None = None) -> tuple[str, ...]:
        """Find registered retained originals inside a directory, even after a rename.

        Args:
            path (Path): Directory to inspect without following links.
            selected_id (str | None): Optional local record to omit from the results.

        Returns:
            tuple[str, ...]: IDs of retained originals found among the descendants.
        """
        return tuple(sorted({record_id for record_id, *_ in self._nested_entries(path, selected_id)}))

    def nested_source_entries(self, path: Path, *, previous_root: Path | None = None) -> tuple[tuple[Path, int, int], ...]:
        """Locate verified retained descendants, including copies moved with their parent.

        Args:
            path (Path): Directory to inspect without following links.
            previous_root (Path | None): Directory location before the parent was moved.

        Returns:
            tuple[tuple[Path, int, int], ...]: Current path, device and inode of each retained descendant.
        """
        return tuple(dict.fromkeys((entry, device, inode) for _, entry, device, inode in self._nested_entries(path, None, source_entries=True, previous_root=previous_root)))

    def _nested_entries(self, path: Path, selected_id: str | None, *, source_entries: bool = False, previous_root: Path | None = None) -> tuple[tuple[str, Path, int, int], ...]:
        """Match retained identities against the directory's current descendants.

        Args:
            path (Path): Directory to inspect.
            selected_id (str | None): Optional local record to skip.
            source_entries (bool): Require unambiguous recovery paths for source exclusions.
            previous_root (Path | None): Directory location before the parent was moved.

        Returns:
            tuple[tuple[str, Path, int, int], ...]: Matching record IDs and observed filesystem entries.
        """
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
                if record.get("forget_pending") is True:
                    continue
                record_id = record["record_id"]
                record_catalogue = record.get("catalogue_path", default_catalogue)
                if (record_catalogue, record_id) == selected_key:
                    continue
                identity = (record["device"], record["inode"])
                tracked.setdefault(identity, []).append(record)

        if not tracked:
            return ()
        nested = []
        for entry, metadata in iter_tree_entry_stats_strict(path):
            for record in tracked.get((metadata.st_dev, metadata.st_ino), ()):
                if not self._matches_identity(entry, metadata, record):
                    continue
                if source_entries and stat.S_ISREG(metadata.st_mode) and metadata.st_nlink > 1:
                    candidates = self._retained_link_paths(path, previous_root, record)
                    if entry not in candidates:
                        continue
                nested.append((record["record_id"], entry, metadata.st_dev, metadata.st_ino))
        return tuple(nested)

    def _retained_link_paths(self, root: Path, previous_root: Path | None, record: dict) -> set[Path]:
        """Resolve registered names without treating other hard links as recovery data.

        Args:
            root (Path): Current source root.
            previous_root (Path | None): Original location of that root.
            record (dict): Retained original with its recorded paths and identity.

        Returns:
            set[Path]: Current verified names of the registered retained entry.

        Raises:
            ValueError: No registered name still identifies the hard-linked entry.
        """
        candidates = set()
        for field in ("retained_path", "deletion_path"):
            value = record.get(field)
            if value is None:
                continue
            recorded = Path(value)
            candidates.add(recorded)
            if previous_root is not None and recorded.is_relative_to(previous_root):
                candidates.add(root / recorded.relative_to(previous_root))
        verified = {candidate for candidate in candidates if self._path_status(candidate, record) == "valid"}
        if not verified:
            raise ValueError(f"Cannot identify the retained original among hard links: {record['retained_path']}")
        return verified

    def delete(self, record_id: str, *, validate_removal: Callable[[Path], None] | None = None) -> None:
        """Delete one explicitly selected retained copy after identity verification.

        The deletion intent and unique same-directory tombstone path are written
        before the rename. A retry can finish an interrupted directory removal
        without losing the registry reference or touching a reused user path.

        Args:
            record_id (str): Stable identifier of the exact record to remove.
            validate_removal (Callable | None): Optional check of the verified path before removal.
                An exception aborts deletion and leaves the data available for review.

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
        if record.get("forget_pending") is True:
            raise KeyError(record_id)
        shared_record = next(
            (item for item in self._read_shared()["records"] if item["record_id"] == record_id and item.get("catalogue_path") == self.catalogue_path.as_posix()),
            None,
        )
        if shared_record is not None and shared_record.get("forget_pending") is True:
            raise KeyError(record_id)
        if record["owner"] != recovery_owner():
            raise ValueError("The retained original belongs to another client.")
        self._merge_shared_records([record])

        retained = Path(record["retained_path"])
        deletion_value = record.get("deletion_path")
        if deletion_value is None:
            if not self._matches_record(retained, record):
                raise ValueError("The retained original is missing or changed identity before deletion.")
            nested = self.nested_record_ids(retained, selected_id=record_id)
            if nested:
                raise ValueError(f"The retained original contains separately registered retained originals: {', '.join(nested)}")
            if validate_removal is not None:
                validate_removal(retained)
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

        # A previous removal can finish before the registry update.
        elif deletion_value is not None:
            data["records"].remove(record)
            self._write(data)
            self._remove_shared_record(record_id)
            return
        else:
            raise ValueError("The retained original is missing or changed identity before deletion.")

        nested = self.nested_record_ids(deletion, selected_id=record_id)
        if nested:
            raise ValueError(f"The retained original contains separately registered retained originals: {', '.join(nested)}")
        if validate_removal is not None:
            validate_removal(deletion)
        assert_no_link_components(deletion)
        remove_entry(deletion)
        sync_directory(deletion.parent)
        data["records"].remove(record)
        self._write(data)
        self._remove_shared_record(record_id)

    def forget_reference(self, record_id: str) -> None:
        """Remove an obsolete registry reference without modifying any filesystem entry.

        A shared ``forget_pending`` marker is written first so a crash between
        the catalogue and shared-index updates cannot make the stale reference
        active again. Retrying this method finishes the registry-only removal.

        Args:
            record_id (str): Stable identifier of a stale retained-original reference.

        Returns:
            None: After the selected reference is absent from both registries.

        Raises:
            KeyError: The reference is absent from both registries.
            ValueError: The reference belongs to another client or still identifies a retained copy.
            OSError: A registry update failed; retrying the same identifier is safe.
        """
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        data = self._read()
        local_record = next((item for item in data["records"] if item["record_id"] == record_id), None)
        shared_data = self._read_shared()
        shared_record = next(
            (item for item in shared_data["records"] if item["record_id"] == record_id and item.get("catalogue_path") == self.catalogue_path.as_posix()),
            None,
        )
        record = shared_record or local_record
        if record is None:
            raise KeyError(record_id)
        if record["owner"] != recovery_owner():
            raise ValueError("The retained original belongs to another client.")
        if shared_record is not None and shared_record.get("forget_pending") is True:
            pass
        elif self._record_status(record)[0] in {"valid", "delete_pending"}:
            raise ValueError("The retained original still matches its recorded identity; delete it explicitly instead.")

        self._merge_shared_records([record])
        self._mark_shared_forget_pending(record_id)
        data["records"] = [item for item in data["records"] if item["record_id"] != record_id]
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
        return RetainedOriginalRegistry._matches_identity(path, info, record)

    @staticmethod
    def _matches_identity(path: Path, info: os.stat_result, record: dict) -> bool:
        """Check inode identity and reject a newer object that reused its inode.

        Args:
            path (Path): Candidate path.
            info (os.stat_result): Non-following metadata of the candidate.
            record (dict): Persisted identity and registration timestamp.

        Returns:
            bool: Whether the candidate still identifies the registered object.
        """
        expected_type = stat.S_IFDIR if record["entry_type"] == "directory" else stat.S_IFREG
        if (info.st_dev, info.st_ino, stat.S_IFMT(info.st_mode)) != (record["device"], record["inode"], expected_type):
            return False
        observed_birth = birthtime_ns(path, info)
        registered_birth = record.get("birthtime_ns")
        if registered_birth is not None:
            return observed_birth == registered_birth
        if observed_birth is None:
            return True

        # Older records predate creation timestamps. A later birth still proves reuse.
        registered_at = datetime.fromisoformat(record["created_at"])
        return observed_birth // 1000 <= round(registered_at.timestamp() * 1_000_000)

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

    def active_source_entries(self) -> tuple[tuple[Path, int, int], ...]:
        """Return verified retained entries indexed across this client's catalogues.

        Returns:
            tuple[tuple[Path, int, int], ...]: Current path, device and inode of each retained entry.
        """
        records = self._read_shared()["records"]
        return self._active_entries(records)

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
        paths = [path for path, _, _ in self._active_entries(records.values())]
        paths.extend(
            (
                self.path,
                self.shared_path.parent,
                self.shared_path,
                self._shared_lock_path(),
            )
        )
        return tuple(dict.fromkeys(path for path in paths if any(path != root and path.is_relative_to(root) for root in normalized_roots)))

    def _active_entries(self, records) -> tuple[tuple[Path, int, int], ...]:
        """Return only same-machine registry paths whose identity remains exact.

        Args:
            records (Iterable[dict]): Registry records to verify against the filesystem.

        Returns:
            tuple[tuple[Path, int, int], ...]: Verified paths and their recorded device and inode.
        """
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        owner = recovery_owner()
        active = []
        for record in records:
            if record.get("forget_pending") is True:
                continue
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
                active.append((path, record["device"], record["inode"]))
        return tuple(dict.fromkeys(active))

    def _shared_lock_path(self) -> Path:
        """Locate the stable sidecar used to serialize shared-index updates.

        Returns:
            Path: Lock path beside the shared index.
        """
        return self.shared_path.with_name(f"{self.shared_path.name}.lock")

    def _read_shared(self) -> dict:
        """Read the shared index while excluding concurrent catalogue writers.

        Returns:
            dict: Validated shared index document.
        """
        self.shared_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        assert_no_link_components(self.shared_path.parent)
        with FileLock(self._shared_lock_path()):
            return self._read_document(self.shared_path)

    def _merge_shared_records(self, records: list[dict]) -> None:
        """Publish local ownership records to the cross-catalogue exclusion index.

        Args:
            records (list[dict]): Local records to merge into the index.

        Returns:
            None: The index reflects the merged records.
        """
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
                if existing.get("forget_pending") is True:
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

                    # Prefer the shared path when both names match or when neither does.
                    if incoming_matches and not existing_matches:
                        existing[field] = incoming_path
                    elif existing_matches and not incoming_matches:
                        record[field] = existing_path
                    elif existing_matches and incoming_matches:
                        record[field] = existing_path
                    else:
                        record[field] = existing_path
                if "deletion_path" in record:
                    existing["deletion_path"] = record["deletion_path"]
            self._write_document(self.shared_path, data)

    def _remove_shared_record(self, record_id: str) -> None:
        """Remove one catalogue-owned record from the shared index.

        Args:
            record_id (str): Stable identifier of the record to remove.

        Returns:
            None: The record is absent from the shared index.
        """
        self.shared_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        assert_no_link_components(self.shared_path.parent)
        with FileLock(self._shared_lock_path()):
            data = self._read_document(self.shared_path)
            data["records"] = [record for record in data["records"] if not (record["record_id"] == record_id and record.get("catalogue_path") == self.catalogue_path.as_posix())]
            self._write_document(self.shared_path, data)

    def _mark_shared_forget_pending(self, record_id: str) -> None:
        """Persist a retryable intent before removing a stale shared record.

        Args:
            record_id (str): Record that is being removed from both indexes.

        Returns:
            None: The matching shared entry is marked for removal.

        Raises:
            KeyError: No shared record exists for this catalogue and identifier.
        """
        self.shared_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        assert_no_link_components(self.shared_path.parent)
        with FileLock(self._shared_lock_path()):
            data = self._read_document(self.shared_path)
            record = next(
                (item for item in data["records"] if item["record_id"] == record_id and item.get("catalogue_path") == self.catalogue_path.as_posix()),
                None,
            )
            if record is None:
                raise KeyError(record_id)
            record["forget_pending"] = True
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
            forget_pending = record.get("forget_pending")
            if forget_pending is not None and type(forget_pending) is not bool:
                raise ValueError(f"Retained-original registry '{path}' contains an invalid forget marker.")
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
