"""Publish and recover journaled swaps for entries and full snapshot trees."""

import hashlib
import json
import os
import stat
from pathlib import Path

from pylizlib.core.os.filesystem.atomic import AtomicFile
from pylizlib.core.os.filesystem.durability import rename_and_sync as _rename_and_sync
from pylizlib.core.os.filesystem.entries import entry_exists, remove_entry
from pylizlib.core.os.filesystem.fingerprints import fingerprint_tree
from pylizlib.core.os.paths.safety import assert_no_link_components
from pylizlib.core.os.snap.domain import validate_directory_component
from pylizlib.core.os.snap.operation import SnapshotOperationPhase, report_phase
from pylizlib.core.os.snap.storage.coordination import verify_catalogue_publication
from pylizlib.core.os.snap.storage.journal.models import ReplacementEntry, ReplacementPublication
from pylizlib.core.os.snap.storage.journal.record import SnapshotTransactionJournal, TransactionRecoveryError
from pylizlib.core.os.snap.storage.retained_originals import RetainedOriginalRegistry


def _identity(path: Path) -> list[int] | None:
    """Read rename-stable evidence of a file or directory's identity.

    Args:
        path (Path): Entry to stat without following a leaf link.

    Returns:
        list[int] | None: Device and inode with timestamps to help detect inode reuse, or None if missing.
    """
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not info.st_ino:
        raise OSError(f"Cannot identify transaction entry '{path}' on this filesystem.")
    return [info.st_dev, info.st_ino, info.st_mtime_ns, getattr(info, "st_birthtime_ns", 0)]


def _content_digest(path: Path) -> str:
    """Fingerprint a regular file or complete directory tree without following links.

    Args:
        path (Path): Published or staged entry to fingerprint.

    Returns:
        str: Type-prefixed SHA-256 digest of the entry's file bytes or tree contents.

    Raises:
        OSError: A file changes while being read or cannot be read.
        ValueError: A directory contains links or special files.
        TransactionRecoveryError: The entry type cannot be safely fingerprinted.
    """
    before = path.lstat()
    if stat.S_ISREG(before.st_mode):
        flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
        digest = hashlib.sha256()
        with os.fdopen(AtomicFile.open_file(path, flags), "rb") as source:
            opened = os.fstat(source.fileno())
            if not os.path.samestat(before, opened):
                raise OSError(f"Transaction file '{path}' changed while opening it.")
            for block in iter(lambda: source.read(1024 * 1024), b""):
                digest.update(block)
            after = os.fstat(source.fileno())
        changed = (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns)
        if os.name != "nt":
            changed = changed or before.st_ctime_ns != after.st_ctime_ns
        if changed:
            raise OSError(f"Transaction file '{path}' changed while fingerprinting it.")
        return f"file:{digest.hexdigest()}"
    if stat.S_ISDIR(before.st_mode):
        manifest = fingerprint_tree(path)
        serialized = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
        after = path.lstat()
        changed = before.st_mtime_ns != after.st_mtime_ns
        if os.name != "nt":
            changed = changed or before.st_ctime_ns != after.st_ctime_ns
        if not os.path.samestat(before, after) or changed:
            raise OSError(f"Transaction tree '{path}' changed while fingerprinting it.")
        return f"directory:{hashlib.sha256(serialized.encode('utf-8')).hexdigest()}"
    raise TransactionRecoveryError(f"Cannot fingerprint unsupported transaction entry '{path}'.")


def _valid_identity(value: object) -> bool:
    """Check a journal identity before trusting it for ownership.

    Args:
        value (object): Decoded identity including device, inode and two timestamps.

    Returns:
        bool: Whether all fields are integers and the inode is usable.
    """
    if not isinstance(value, list) or len(value) != 4:
        return False
    if not all(type(part) is int for part in value):
        return False
    inode = value[1]
    return type(inode) is int and inode > 0


def _valid_content_digest(value: object) -> bool:
    """Check a persisted file or directory fingerprint.

    Args:
        value (object): Journal value to validate.

    Returns:
        bool: Whether the value contains a supported kind and SHA-256 digest.
    """
    if not isinstance(value, str) or ":" not in value:
        return False
    kind, digest = value.split(":", 1)
    return kind in {"file", "directory"} and len(digest) == 64 and all(character in "0123456789abcdef" for character in digest)


def rename_and_sync(source: Path, target: Path, **options) -> None:
    """Recheck remote identity before moving a journalled tree.

    Args:
        source (Path): Existing entry to rename.
        target (Path): Destination name for the entry.
        options (dict[str, object]): Keyword options passed to the durable rename implementation.

    Returns:
        None: The rename and supported parent-directory syncs complete.

    Raises:
        OSError: Identity verification, rename, or a supported durability flush fails.
    """
    verify_catalogue_publication()
    _rename_and_sync(source, target, **options)


class ReplacementSwap:
    """Operate on one validated set of staging, live and original-copy paths.

    Attributes:
        stage (Path): Private entry ready for publication or parked during rollback.
        destination (Path): Live name assigned to the staged entry on publication.
        backup (Path): Private name used to hold the displaced original.
        original (Path): Live name before publication, including its original spelling.
        had_original (bool): Whether the operation planned to replace an existing entry.
        publication (ReplacementPublication | None): Persisted identities, absent before publication is prepared.
        tracked (bool): Whether the journal format records publication identities.
        portable (bool): Whether paths are constrained to one shared filesystem scope.
        content_tracked (bool): Whether journal recovery requires a staged-content fingerprint.
    """

    def __init__(
        self,
        entry: ReplacementEntry,
        *,
        tracked: bool = True,
        portable: bool = False,
        content_tracked: bool = False,
    ):
        """Bind the paths and check the shape of any recorded ownership evidence.

        Args:
            entry (ReplacementEntry): Swap issued by the writer or checked by the recovery path validator.
            tracked (bool): Whether the journal format records publication identities.
            portable (bool): Interpret identity independently of the mount device number.
            content_tracked (bool): Whether recovery requires a staged-content fingerprint.

        Returns:
            None: When the entry's publication record is valid or still absent.
        """
        self.stage = Path(entry["stage"])
        self.destination = Path(entry["destination"])
        self.backup = Path(entry["backup"])
        self.original = self.destination.with_name(entry.get("original_name", self.destination.name))
        self.had_original = entry["had_original"]
        self.publication: ReplacementPublication | None = None
        self.tracked = tracked
        self.portable = portable
        self.content_tracked = content_tracked
        if tracked and "publication" in entry:
            proof = entry["publication"]
            if not isinstance(proof, dict) or not _valid_identity(proof.get("staged")) or "original" not in proof:
                raise self._conflict("invalid publication record")
            if not (_valid_identity(proof["original"]) if self.had_original else proof["original"] is None):
                raise self._conflict("invalid original identity")
            staged_digest = proof.get("staged_digest")
            if staged_digest is not None and not _valid_content_digest(staged_digest):
                raise self._conflict("invalid staged content fingerprint")
            if content_tracked and staged_digest is None:
                raise self._conflict("staged content fingerprint is missing")
            original_digest = proof.get("original_digest")
            if original_digest is not None and (not self.had_original or not _valid_content_digest(original_digest)):
                raise self._conflict("invalid original content fingerprint")
            if content_tracked and self.had_original and original_digest is None:
                raise self._conflict("original content fingerprint is missing")
            self.publication = proof

    def record(self) -> ReplacementPublication:
        """Read the complete swap's identities before the first visible move.

        Returns:
            ReplacementPublication: Evidence to persist in the journal before moving either entry.

        Raises:
            FileExistsError: A new destination or a conflicting private name appeared.
            FileNotFoundError: An expected original or the completed staging copy is missing.
        """
        for path in (self.stage, self.destination, self.backup):
            assert_no_link_components(path.parent)
        staged = _identity(self.stage)
        original = _identity(self.original)
        if staged is None:
            raise FileNotFoundError(f"Staging copy '{self.stage}' is missing.")
        if self.had_original:
            same_spelling = self.original.name == self.destination.name or any(child.name == self.original.name for child in self.original.parent.iterdir())
            if original is None or not same_spelling:
                raise FileNotFoundError(f"Destination '{self.original}' disappeared before publication.")
        if not self.had_original and original is not None:
            raise FileExistsError(f"Destination '{self.destination}' appeared before publication.")
        if entry_exists(self.backup):
            raise FileExistsError(f"Backup path '{self.backup}' appeared before publication.")
        return {
            "staged": staged,
            "original": original,
            "staged_digest": _content_digest(self.stage),
            "original_digest": _content_digest(self.original) if self.had_original else None,
        }

    def publish(self) -> None:
        """Publish the journaled copy, including resuming after the original was moved aside.

        Returns:
            None: After moving the expected entries and syncing their names.

        Raises:
            TransactionRecoveryError: The observed entry identities conflict with the journal.
            FileExistsError: Another process occupied a name before the exclusive rename.
        """
        proof = self.publication
        if proof is None or not self._same_published(self.stage, proof):
            raise self._conflict("the staging copy does not match the publication record")
        if entry_exists(self.backup):
            if not self._same_identity(_identity(self.backup), proof["original"]):
                raise self._conflict("the backup does not match the original")
            self._verify_original_backup(proof)
        elif self.had_original:
            if not self._same_identity(_identity(self.original), proof["original"]):
                raise self._conflict("the original changed before publication")
            rename_and_sync(self.original, self.backup, exclusive=True)
            if not self._same_identity(_identity(self.backup), proof["original"]):
                raise self._conflict("the entry moved to backup does not match the original")
            self._verify_original_backup(proof)

        rename_and_sync(self.stage, self.destination, exclusive=True)
        if not self._same_published(self.destination, proof):
            raise self._conflict("the published entry does not match the staging copy")

    def rollback(self) -> None:
        """Restore an original and park any copy published by this transaction.

        Returns:
            None: After an unambiguous rollback or if nothing was displaced.

        Raises:
            TransactionRecoveryError: A conflicting entry or missing recovery copy requires review.
        """
        proof = self.publication
        have_backup = entry_exists(self.backup)
        if proof is None:
            if have_backup and (self.tracked or entry_exists(self.destination) or entry_exists(self.original)):
                raise self._conflict("the journal cannot identify the entries at the destination and backup names")
            if not self.tracked and not self.had_original and not entry_exists(self.stage) and entry_exists(self.destination):
                raise self._conflict("the journal cannot identify the entry at the destination")
        else:
            stage_identity = _identity(self.stage)
            if stage_identity is not None and not self._same_identity(stage_identity, proof["staged"]):
                raise self._conflict(f"unexpected entry at staging path '{self.stage}'")

            # A previous recovery attempt may have parked the published tree here.
            # Recheck its contents on every retry before removing staging.
            if stage_identity is not None:
                if proof.get("staged_digest") is None:
                    raise self._conflict("staged content cannot be verified before rollback cleanup")
                if not self._same_published(self.stage, proof):
                    raise self._conflict("the staged content changed before rollback resumed")
            if have_backup and not self._same_identity(_identity(self.backup), proof["original"]):
                raise self._conflict("the backup does not match the original")
            destination_identity = _identity(self.destination)
            same_object = self._same_object(destination_identity, proof["staged"])
            if stage_identity is None and same_object and not self._content_matches(self.destination, proof):
                raise self._conflict("the published content changed after publication")
            published = stage_identity is None and self._same_published(self.destination, proof)
            if published:
                if self.had_original and not have_backup:
                    raise self._conflict("the original backup is missing")

                # Park instead of deleting at the live name. A crash can then
                # resume rollback from staging without mistaking the original for our copy.
                self._move_without_overwriting(self.destination, self.stage)
                if not self._same_identity(_identity(self.stage), proof["staged"]):
                    self._move_without_overwriting(self.stage, self.destination)
                    raise self._conflict("the destination changed while it was being moved back to staging")
                if not self._same_published(self.stage, proof):
                    raise self._conflict("the published content changed while it was being parked for rollback")

        if have_backup:
            if entry_exists(self.destination) or entry_exists(self.original):
                raise self._conflict("a different entry occupies the destination")
            self._move_without_overwriting(self.backup, self.original)
            if proof is not None and not self._same_identity(_identity(self.original), proof["original"]):
                raise self._conflict("the restored entry does not match the original")

    def complete(self, *, committed: bool) -> None:
        """Complete a decided publication, or confirm its destination before cleanup.

        Args:
            committed (bool): Whether only post-commit cleanup remains.

        Returns:
            None: When the publication can be considered complete.

        Raises:
            TransactionRecoveryError: The recorded copy cannot be published or confirmed safely.
        """
        proof = self.publication
        if self.tracked and proof is None:
            raise self._conflict("the publication record is missing")
        if entry_exists(self.stage):
            if committed:
                raise self._conflict("the staging path is occupied after commit")
            if self.tracked:
                self.publish()
            else:
                if entry_exists(self.destination) or entry_exists(self.original):
                    raise self._conflict("the legacy journal cannot identify the occupied destination")
                self._move_without_overwriting(self.stage, self.destination)
            if proof is not None:
                self._verify_original_backup(proof)
            elif entry_exists(self.backup):
                raise self._conflict("the journal cannot verify original backup content before cleanup")
            return
        if not entry_exists(self.destination):
            raise self._conflict("the published destination is missing")
        if proof is not None:
            if not committed and not self._same_published(self.destination, proof):
                raise self._conflict("the destination does not match the published copy")
            self._verify_original_backup(proof)
        elif entry_exists(self.backup):
            raise self._conflict("the journal cannot verify original backup content before cleanup")

    def _same_identity(self, current: list[int] | None, recorded: list[int] | None) -> bool:
        """Compare durable entry evidence within the appropriate filesystem boundary.

        Args:
            current (list[int] | None): Entry evidence from the current mount, or None for an absent entry.
            recorded (list[int] | None): Evidence persisted before publication.

        Returns:
            bool: True if both entries are absent or match. Shared swaps compare inode and modification time
                and use the birth time when both clients provide it. Their validated scope binds the device.
        """
        if not self.portable or current is None or recorded is None:
            return current == recorded
        return current[1:3] == recorded[1:3] and (not current[3] or not recorded[3] or current[3] == recorded[3])

    def _same_object(self, current: list[int] | None, recorded: list[int] | None) -> bool:
        """Check whether a timestamp-changing entry is still the staged inode.

        Args:
            current (list[int] | None): Current entry identity.
            recorded (list[int] | None): Staged identity persisted in the journal.

        Returns:
            bool: Whether both identities refer to the same entry in this journal scope.
        """
        if current is None or recorded is None:
            return False
        return current[1] == recorded[1] if self.portable else current[:2] == recorded[:2]

    @staticmethod
    def _content_matches(path: Path, proof: ReplacementPublication) -> bool:
        """Check content when the journal has a staged-content fingerprint.

        Args:
            path (Path): Current staged or published entry.
            proof (ReplacementPublication): Publication evidence from the journal.

        Returns:
            bool: True for legacy evidence without a digest or matching v5 content.
        """
        expected = proof.get("staged_digest")
        return expected is None or _content_digest(path) == expected

    def _verify_original_backup(self, proof: ReplacementPublication) -> None:
        """Confirm the retained original still matches its pre-publication contents.

        Args:
            proof (ReplacementPublication): Persisted identity and content evidence.

        Returns:
            None: When the backup is absent or still matches the recorded original.

        Raises:
            TransactionRecoveryError: The backup is unexpected, changed or unverifiable.
        """
        if not entry_exists(self.backup):
            return
        if not self.had_original or not self._same_identity(_identity(self.backup), proof["original"]):
            raise self._conflict("the backup does not match the original")
        expected = proof.get("original_digest")
        if expected is None:
            raise self._conflict("the original backup has no content fingerprint")
        if _content_digest(self.backup) != expected:
            raise self._conflict("the original backup content changed after publication")

    def _same_published(self, path: Path, proof: ReplacementPublication) -> bool:
        """Verify a staged entry by stable object identity and content where recorded.

        Renaming a file can change timestamp fields on some filesystems. A v5
        SHA-256 fingerprint is the authoritative content check across that move.

        Args:
            path (Path): Staging or destination name to verify.
            proof (ReplacementPublication): Publication evidence from the journal.

        Returns:
            bool: Whether the entry is the staged object and has the recorded content.
        """
        identity = _identity(path)
        if proof.get("staged_digest") is None:
            return self._same_identity(identity, proof["staged"])
        return self._same_object(identity, proof["staged"]) and self._content_matches(path, proof)

    def _move_without_overwriting(self, source: Path, target: Path) -> None:
        """Move a recovery entry without overwriting a name created between checks.

        Args:
            source (Path): Entry to move.
            target (Path): Expected vacant destination.

        Returns:
            None: After rename and directory flush attempts.
        """
        try:
            rename_and_sync(source, target, exclusive=True)
        except FileExistsError as error:
            raise self._conflict(f"'{target}' was recreated while recovering '{source}'") from error

    def _conflict(self, reason: str) -> TransactionRecoveryError:
        """Report a conflict and name the available original's recovery location.

        Args:
            reason (str): Specific cause of the conflict.

        Returns:
            TransactionRecoveryError: Error describing the affected live and backup paths.
        """
        return TransactionRecoveryError(f"Cannot resolve replacement at '{self.destination}': {reason}. Original backup path: '{self.backup}'.")


def publish_replacements(journal: SnapshotTransactionJournal) -> None:
    """Persist every staged identity before any live replacement and publish in order.

    Args:
        journal (SnapshotTransactionJournal): Prepared journal listing the complete set of replacements.

    Returns:
        None: After all staged entries are published.
    """
    report_phase(SnapshotOperationPhase.PUBLISHING)
    entries = journal.payload["payload"]["entries"]
    for entry in entries:
        entry["publication"] = ReplacementSwap(entry).record()
    publication_states = {entry["folder_id"]: "staged" for entry in entries}
    journal.update_payload(entries=entries, publication_states=publication_states)
    for entry in entries:
        publication_states[entry["folder_id"]] = "publishing"
        journal.update_payload(publication_states=publication_states)
        ReplacementSwap(entry).publish()
        publication_states[entry["folder_id"]] = "published"
        journal.update_payload(publication_states=publication_states)


def _rollback_retained_ids(data: dict, entries: list[ReplacementEntry]) -> list[str]:
    """Select staged entries that may have been visible to another process.

    Args:
        data (dict): Journal payload containing any per-entry publication states.
        entries (list[ReplacementEntry]): Validated replacement entries.

    Returns:
        list[str]: Folder IDs whose staged data must be retained on rollback.
    """
    states = data.get("publication_states")
    entry_ids = [entry["folder_id"] for entry in entries]
    if isinstance(states, dict) and all(folder_id in states for folder_id in entry_ids):
        return [folder_id for folder_id in entry_ids if states[folder_id] in ("publishing", "published")]

    # Older journals did not persist per-entry publication progress.
    return [entry["folder_id"] for entry in entries if isinstance(entry.get("publication"), dict)]


def rollback_replacements(
    journal: SnapshotTransactionJournal,
    entries: list[ReplacementEntry],
    *,
    retained_registry: RetainedOriginalRegistry | None = None,
) -> None:
    """Restore independent targets and record that only staging cleanup remains.

    Args:
        journal (SnapshotTransactionJournal): Active rollback journal.
        entries (list[ReplacementEntry]): Validated paths and any recorded publication identities.
        retained_registry (RetainedOriginalRegistry | None): Optional registry that preserves published staging copies after rollback.

    Returns:
        None: Once every swap has rolled back and its temporary or retained copies are durable.

    Raises:
        TransactionRecoveryError: Conflicts remain or the recorded rollback phase is invalid.
    """
    tracked = journal.tracks_publication
    swaps = [
        ReplacementSwap(
            entry,
            tracked=tracked,
            portable=journal.portable_swap,
            content_tracked=journal.tracks_content,
        )
        for entry in entries
    ]
    data = journal.payload["payload"]
    if tracked and "rollback_swaps_complete" in data:
        if data["rollback_swaps_complete"] is not True:
            raise TransactionRecoveryError("Replacement rollback cleanup has unresolved original backups.")
        if retained_registry is None and any(entry_exists(swap.backup) for swap in swaps):
            raise TransactionRecoveryError("Replacement rollback cleanup has unresolved original backups.")
        if retained_registry is not None and "rollback_retained" not in data:
            journal.update_payload(rollback_retained=_rollback_retained_ids(data, entries))
    else:
        conflicts = []
        for swap in reversed(swaps):
            try:
                swap.rollback()
            except TransactionRecoveryError as error:
                conflicts.append(error)
        if len(conflicts) == 1:
            raise conflicts[0]
        if conflicts:
            raise TransactionRecoveryError("\n".join(str(error) for error in conflicts))
        if tracked:
            journal.update_payload(
                rollback_swaps_complete=True,
                rollback_retained=_rollback_retained_ids(data, entries),
            )

    if retained_registry is not None and tracked:
        retained_ids = data.get("rollback_retained")
        entry_ids = {entry["folder_id"] for entry in entries}
        if not isinstance(retained_ids, list) or any(not isinstance(folder_id, str) or folder_id not in entry_ids for folder_id in retained_ids):
            raise TransactionRecoveryError("Replacement rollback retained-copy list is invalid.")
        retained_entries = []
        for entry, swap in zip(entries, swaps, strict=True):
            if entry["folder_id"] not in retained_ids:
                remove_entry(swap.stage)
                continue
            proof = swap.publication
            if proof is None:
                raise swap._conflict("the rollback copy has no staged identity")
            stage_exists = entry_exists(swap.stage)
            backup_exists = entry_exists(swap.backup)
            if stage_exists and backup_exists:
                raise swap._conflict("both staging and retained-copy paths are occupied")
            if stage_exists:
                if not swap._same_object(_identity(swap.stage), proof["staged"]):
                    raise swap._conflict("the staged rollback copy has an unexpected identity")
                swap._move_without_overwriting(swap.stage, swap.backup)
            if entry_exists(swap.backup):
                if not swap._same_object(_identity(swap.backup), proof["staged"]):
                    raise swap._conflict("the retained rollback copy has an unexpected identity")
                retained_entries.append(entry)
        if retained_entries:
            retained_registry._register_rollback_transaction(
                journal.workspace.name,
                f"rollback_{journal.payload.get('operation', 'replacement')}",
                retained_entries,
            )
    else:
        for swap in swaps:
            remove_entry(swap.stage)


def _snapshot_replacement(journal: SnapshotTransactionJournal) -> ReplacementEntry:
    """Derive the only permitted paths for the journaled snapshot-tree swap.

    Args:
        journal (SnapshotTransactionJournal): Journal scoped to the catalogue root.

    Returns:
        ReplacementEntry: Replacement using only the validated snapshot ID and workspace.
    """
    data = journal.payload["payload"]
    snapshot_id = validate_directory_component(data.get("snapshot_id"), "transaction snapshot ID")
    if type(data.get("had_original")) is not bool:
        raise TransactionRecoveryError("Snapshot-tree journal 'had_original' must be a boolean.")
    entry: ReplacementEntry = {
        "folder_id": snapshot_id,
        "destination": str(journal.scope_root / snapshot_id),
        "stage": str(journal.workspace / "snapshot"),
        "backup": str(journal.workspace / "original"),
        "had_original": data["had_original"],
    }
    if "publication" in data:
        entry["publication"] = data["publication"]
    return entry


def publish_snapshot_replacement(journal: SnapshotTransactionJournal) -> None:
    """Persist the complete tree's identity and decide publication before moving it.

    Args:
        journal (SnapshotTransactionJournal): Prepared journal owning the staged and original paths.

    Returns:
        None: After the snapshot tree has been published and committed.
    """
    entry = _snapshot_replacement(journal)
    entry["publication"] = ReplacementSwap(entry).record()
    journal.update_payload(publication=entry["publication"])
    report_phase(SnapshotOperationPhase.PUBLISHING)
    journal.set_state("commit_decided")
    ReplacementSwap(entry).publish()
    journal.set_state("committed")


def _recover_snapshot_tree(journal: SnapshotTransactionJournal, state: str) -> None:
    """Finish or undo a whole-snapshot publication using its private staging tree.

    Args:
        journal (SnapshotTransactionJournal): Live journal owning the workspace, durable state and cleanup.
        state (str): Known journal decision.

    Returns:
        None: After resolving the swap when it is safe to do so.

    Raises:
        TransactionRecoveryError: The journal is invalid, ambiguous or cannot be recovered safely; unresolved work
            is retained.
    """
    entry = _snapshot_replacement(journal)
    if state in {"prepared", "rollback_decided"}:
        rollback_replacements(journal, [entry])
    else:
        ReplacementSwap(
            entry,
            tracked=journal.tracks_publication,
            portable=journal.portable_swap,
            content_tracked=journal.tracks_content,
        ).complete(committed=state == "committed")
        if state == "commit_decided":
            journal.set_state("committed")
    journal.cleanup()
