"""Describe versioned snapshot transaction journals and their payloads."""

import json
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

TRANSACTION_DIRECTORY = ".pyliz_transactions"
JOURNAL_FILENAME = "journal.json"
TRACKED_REPLACEMENT_OPERATIONS = {"install", "restore_associations_manifest", "snapshot_tree", "sync"}
VALID_STATES = {"prepared", "rollback_decided", "commit_decided", "committed"}
JournalState = Literal["prepared", "rollback_decided", "commit_decided", "committed"]


class MetadataPaths(TypedDict):
    """Name exact previous/proposed JSON versions inside one journal workspace.

    Attributes:
        old (str): Workspace-relative filename containing previous metadata bytes.
        new (str): Workspace-relative filename containing proposed metadata bytes.
        target (str): Active metadata basename below the snapshot directory.
    """

    old: str
    new: str
    target: str


class ReplacementPublication(TypedDict):
    """Identify the staged and original entries before either name changes.

    Attributes:
        staged (list[int]): Device, inode, modification time and birth time of the staged entry.
        original (list[int] | None): Same identity for the live entry, or None if it did not exist.
    """

    staged: list[int]
    original: list[int] | None


class ReplacementEntry(TypedDict):
    """Describe one directory swap; validators retain operation-specific policies.

    Attributes:
        folder_id (str): Non-empty stable association identity; physical storage uses its digest, so it need not
            be a path component.
        stage (str): Staged tree path, with interpretation defined by the operation.
        destination (str): Publication target path.
        backup (str): Generated path retaining the original destination.
        had_original (bool): Whether the target existed before publication.
        stage_root (NotRequired[str]): Optional shared staging root, used for install merge.
        merge_child (NotRequired[bool]): Optional flag identifying a top-level merge child.
        original_name (NotRequired[str]): Existing merge entry spelling when it differs from the incoming name.
        publication (NotRequired[ReplacementPublication]): Ownership evidence persisted before a v3 swap.
    """

    folder_id: str
    stage: str
    destination: str
    backup: str
    had_original: bool
    stage_root: NotRequired[str]
    merge_child: NotRequired[bool]
    original_name: NotRequired[str]
    publication: NotRequired[ReplacementPublication]


class EditEntry(TypedDict):
    """Persist relative names for a staged rename, removal or addition.

    Attributes:
        source (NotRequired[str]): Original basename, omitted for additions.
        target (str | None): Final basename, or None for a removal.
        staged (str): Unique workspace-relative staging basename.
    """

    source: NotRequired[str]
    target: str | None
    staged: str


class JournalEnvelope(TypedDict):
    """Describe persisted journal envelopes without discarding unknown fields.

    Attributes:
        version (int): Format version: 1 for legacy/general operations, 2 for edit rollback and 3 for tracked swaps.
        scope_root (str): Resolved scope path serialized with forward slashes.
        operation (str): Operation discriminator used by the recovery coordinator.
        state (JournalState): Durable decision; allowed names do not impose an FSM.
        payload (dict): Operation-specific fields, validated by its handler.
    """

    version: int
    scope_root: str
    operation: str
    state: JournalState
    payload: dict


class JournalCodec:
    """Encode and validate versioned envelopes without normalizing their values."""

    @staticmethod
    def encode(payload: dict) -> str:
        """Encode journal data using the existing two-space JSON representation.

        Args:
            payload (dict): Envelope and operation data, including unknown fields.

        Returns:
            str: JSON with two-space indentation and no added terminal newline.

        Raises:
            TypeError: If a value is not JSON serializable.
        """
        return json.dumps(payload, indent=2)

    @staticmethod
    def validate(payload: dict, scope_root: Path) -> None:
        """Validate legacy envelopes and operation-specific journal versions.

        Args:
            payload (dict): Decoded journal, checked without copying or coercion.
            scope_root (Path): Resolved path expected to own this journal.

        Returns:
            None: If the envelope is valid; operation data is validated separately.

        Raises:
            TransactionRecoveryError: If version, scope, operation, state or payload shape is invalid. Existing
                equality semantics for v1 are retained; newer formats require an integer version and its matching operation.
        """
        from pylizlib.core.os.snap.storage.transactions import TransactionRecoveryError

        if not isinstance(payload, dict):
            raise TransactionRecoveryError("Unsupported snapshot transaction journal version.")
        version = payload.get("version")
        operation = payload.get("operation")
        if version != 1:
            supported = isinstance(operation, str) and (version == 2 and operation == "edit" or version == 3 and operation in TRACKED_REPLACEMENT_OPERATIONS)
            if type(version) is not int or not supported:
                raise TransactionRecoveryError("Unsupported snapshot transaction journal version.")
        if payload.get("scope_root") != scope_root.as_posix():
            raise TransactionRecoveryError("Transaction journal belongs to another storage scope.")
        if not isinstance(payload.get("operation"), str):
            raise TransactionRecoveryError("Transaction journal operation must be a string.")
        if payload.get("state") not in VALID_STATES:
            raise TransactionRecoveryError("Transaction journal has an invalid state.")
        if not isinstance(payload.get("payload"), dict):
            raise TransactionRecoveryError("Transaction journal payload must be an object.")
