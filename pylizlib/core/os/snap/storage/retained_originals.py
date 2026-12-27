"""Persist identities of user originals retained after snapshot publication."""

from __future__ import annotations

import hashlib
import json
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from pylizlib.core.os.snap.domain import SnapshotSettings
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.client_state import client_state_root, stable_identity
from pylizlib.core.os.snap.storage.paths import CATALOGUE_ID_FILENAME

RETAINED_ORIGINALS_FILENAME = ".pyliz_retained_originals.json"
RETAINED_ORIGINALS_FORMAT = "pyliz-retained-originals"
RETAINED_ORIGINALS_VERSION = 1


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
    """Atomically record retained trees that must stay outside later captures.

    The registry lives beside the catalogue's other local state, never inside
    an associated source tree. Exact path and file identity checks prevent a
    user-created file that later reuses a generated name from being omitted.
    """

    def __init__(self, path_catalogue: Path):
        """Bind retained-original records to the supplied catalogue.

        Args:
            path_catalogue (Path): Catalogue directory that owns the registry file.

        Returns:
            None: The registry path is captured without reading it.
        """
        self.path = Path(path_catalogue) / RETAINED_ORIGINALS_FILENAME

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
        return cls(directory)

    def register_transaction(self, snapshot_id: str, operation_id: str, operation: str, entries: list[dict]) -> None:
        """Register each still-present original retained by a committed transaction.

        Args:
            snapshot_id (str): Snapshot whose destination was published.
            operation_id (str): Transaction ID used to make retries idempotent.
            operation (str): Operation label stored for diagnostics.
            entries (list[dict]): Validated replacement entries from the persistent journal.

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
        for entry in entries:
            if not isinstance(entry, dict) or entry.get("had_original") is not True or not isinstance(entry.get("backup"), str):
                continue
            retained_path = Path(entry["backup"]).absolute()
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
            identity_key = f"{operation_id}\0{retained_path.as_posix()}"
            record_id = hashlib.sha256(identity_key.encode("utf-8")).hexdigest()
            records[record_id] = {
                "record_id": record_id,
                "snapshot_id": snapshot_id,
                "operation_id": operation_id,
                "operation": operation,
                "original_path": Path(entry["destination"]).absolute().as_posix(),
                "retained_path": retained_path.as_posix(),
                "device": info.st_dev,
                "inode": info.st_ino,
                "owner": owner,
                "entry_type": entry_type,
                "created_at": created_at,
            }
        data["records"] = list(records.values())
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
            record_id = hashlib.sha256(f"{operation_id}\0{retained_path.as_posix()}".encode("utf-8")).hexdigest()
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
        self._write(data)

    def active_paths(self) -> tuple[Path, ...]:
        """Return retained entries whose current path still has the recorded identity.

        Returns:
            tuple[Path, ...]: Exact retained paths that can safely be omitted from a source traversal.

        Raises:
            OSError: A path inspection failed for a reason other than absence.
            ValueError: The persisted registry is malformed.
        """
        active = []
        from pylizlib.core.os.snap.storage.journal.record import recovery_owner

        owner = recovery_owner()
        for record in self._read()["records"]:
            if record["owner"] != owner:
                continue
            path = Path(record["retained_path"])
            try:
                info = path.lstat()
            except FileNotFoundError:
                continue
            expected_type = stat.S_IFDIR if record["entry_type"] == "directory" else stat.S_IFREG
            if info.st_dev == record["device"] and info.st_ino == record["inode"] and stat.S_IFMT(info.st_mode) == expected_type:
                active.append(path)
        return tuple(active)

    def paths_below(self, roots: tuple[Path, ...]) -> tuple[Path, ...]:
        """Select active retained entries nested below any supplied source root.

        Args:
            roots (tuple[Path, ...]): Live source roots whose descendants will be traversed.

        Returns:
            tuple[Path, ...]: Exact generated paths below those roots, excluding the roots themselves.
        """
        normalized_roots = tuple(Path(root).absolute() for root in roots)
        return tuple(path for path in self.active_paths() if any(path != root and path.is_relative_to(root) for root in normalized_roots))

    def _read(self) -> dict:
        """Read and validate the versioned registry document.

        Returns:
            dict: Registry envelope with its validated records.

        Raises:
            OSError: The registry cannot be read.
            ValueError: The registry version or a record field is invalid.
        """
        try:
            raw = SnapshotSerializer.read_text(self.path)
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
            raise ValueError(f"Retained-original registry '{self.path}' has an invalid format.")
        seen = set()
        for record in data["records"]:
            if not isinstance(record, dict):
                raise ValueError(f"Retained-original registry '{self.path}' contains an invalid entry.")
            required_strings = ("record_id", "snapshot_id", "operation_id", "operation", "original_path", "retained_path", "owner", "entry_type", "created_at")
            if any(not isinstance(record.get(key), str) or not record[key] for key in required_strings):
                raise ValueError(f"Retained-original registry '{self.path}' contains an invalid entry.")
            if record["entry_type"] not in {"file", "directory"} or type(record.get("device")) is not int or type(record.get("inode")) is not int:
                raise ValueError(f"Retained-original registry '{self.path}' contains an invalid entry identity.")
            if not Path(record["original_path"]).is_absolute() or not Path(record["retained_path"]).is_absolute():
                raise ValueError(f"Retained-original registry '{self.path}' contains a relative path.")
            if record["record_id"] in seen:
                raise ValueError(f"Retained-original registry '{self.path}' contains duplicate records.")
            seen.add(record["record_id"])
        return data

    def _write(self, data: dict) -> None:
        """Publish the complete registry atomically.

        Args:
            data (dict): Validated registry document to encode.

        Returns:
            None: The updated registry was published.
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        SnapshotSerializer.write_text(self.path, json.dumps(data, ensure_ascii=False, indent=2))
