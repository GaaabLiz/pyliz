"""Describe versioned snapshot transaction journals and their payloads."""

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal, NotRequired, TypedDict

from pylizlib.core.os.snap.domain import validate_directory_component

TRANSACTION_DIRECTORY = ".pyliz_transactions"
JOURNAL_FILENAME = "journal.json"
TRACKED_REPLACEMENT_OPERATIONS = {"install", "restore_associations_manifest", "snapshot_tree", "sync"}
PORTABLE_JOURNAL_VERSION = 4
CATALOGUE_ROOT_OPERATIONS = {"snapshot_tree", "restore_associations_manifest"}
LOCAL_DESTINATION_OPERATIONS = {"install", "remove_associations", "restore_associations", "restore_associations_manifest"}
PORTABLE_JOURNAL_OPERATIONS = CATALOGUE_ROOT_OPERATIONS | LOCAL_DESTINATION_OPERATIONS | {"edit", "sync"}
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
        version (int): Journal format, with relative scopes and local-destination ownership from version 4.
        scope_root (str): Legacy absolute scope, or v4 catalogue-relative snapshot name or ".".
        owner (NotRequired[str]): Host identity for v4 operations that modify local directories.
        operation (str): Operation discriminator used by the recovery coordinator.
        state (JournalState): Durable decision; allowed names do not impose an FSM.
        payload (dict): Operation-specific fields, validated by its handler.
    """

    version: int
    scope_root: str
    owner: NotRequired[str]
    operation: str
    state: JournalState
    payload: dict


class JournalCodec:
    """Validate journal envelopes and translate catalogue-scoped paths at the storage boundary."""

    @staticmethod
    def scope_name(scope_root: Path, operation: str) -> str:
        """Name a v4 scope within the catalogue.

        Args:
            scope_root (Path): Actual directory containing the transaction workspace.
            operation (str): Operation that decides whether the scope is the catalogue or a snapshot.

        Returns:
            str: "." at catalogue level, otherwise the snapshot's directory name.
        """
        return "." if operation in CATALOGUE_ROOT_OPERATIONS else scope_root.name

    @staticmethod
    def encode(payload: dict, scope_root: Path | None = None) -> str:
        """Encode journal data using the existing two-space JSON representation.

        Args:
            payload (dict): Envelope and operation data, including unknown fields.
            scope_root (Path | None): Scope of a v4 sync journal whose absolute in-memory paths must be encoded.

        Returns:
            str: JSON with two-space indentation and no added terminal newline.

        Raises:
            TypeError: If a value is not JSON serializable.
        """
        if scope_root is not None and payload.get("version") == PORTABLE_JOURNAL_VERSION and payload["operation"] == "sync":

            def relative_name(value: str) -> str:
                """Encode an absolute direct child as a portable name.

                Args:
                    value (str): Fully resolved sync path inside the current snapshot.

                Returns:
                    str: Single path component.
                """
                path = Path(value)
                if path.parent != scope_root:
                    raise ValueError(f"Sync journal path '{path}' escaped its snapshot.")
                return validate_directory_component(path.name, "sync journal path")

            payload = dict(payload, payload=_sync_with_paths(payload["payload"], relative_name))
        return json.dumps(payload, indent=2)

    @staticmethod
    def decode(payload: dict, scope_root: Path) -> dict:
        """Validate a persisted journal and resolve its shared sync paths locally.

        Args:
            payload (dict): Decoded JSON before portable names are materialized.
            scope_root (Path): Actual scope on the current computer.

        Returns:
            dict: Validated journal with native sync paths for the existing recovery handlers.
        """
        JournalCodec.validate(payload, scope_root)
        if payload["version"] != PORTABLE_JOURNAL_VERSION or payload["operation"] != "sync":
            return payload

        def local_path(name: str) -> str:
            """Resolve only validated direct children of the actual scope.

            Args:
                name (str): Stored portable path component.

            Returns:
                str: Absolute native path under the current snapshot.
            """
            return str(scope_root / validate_directory_component(name, "sync journal path"))

        return dict(payload, payload=_sync_with_paths(payload["payload"], local_path))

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
        from pylizlib.core.os.snap.storage.journal.record import TransactionRecoveryError

        if not isinstance(payload, dict):
            raise TransactionRecoveryError("Unsupported snapshot transaction journal version.")
        version = payload.get("version")
        operation = payload.get("operation")
        if version != 1:
            supported = isinstance(operation, str) and (
                version == 2 and operation == "edit" or version == 3 and operation in TRACKED_REPLACEMENT_OPERATIONS or version == PORTABLE_JOURNAL_VERSION and operation in PORTABLE_JOURNAL_OPERATIONS
            )
            if type(version) is not int or not supported:
                raise TransactionRecoveryError("Unsupported snapshot transaction journal version.")
        expected_scope = JournalCodec.scope_name(scope_root, operation) if version == PORTABLE_JOURNAL_VERSION else scope_root.as_posix()
        if payload.get("scope_root") != expected_scope:
            raise TransactionRecoveryError("Transaction journal belongs to another storage scope.")
        if version == PORTABLE_JOURNAL_VERSION and operation in LOCAL_DESTINATION_OPERATIONS:
            owner = payload.get("owner")
            if not isinstance(owner, str) or re.fullmatch("[0-9a-f]{64}", owner) is None:
                raise TransactionRecoveryError("Local-folder transaction journal is missing a valid origin computer.")
        if not isinstance(payload.get("operation"), str):
            raise TransactionRecoveryError("Transaction journal operation must be a string.")
        if payload.get("state") not in VALID_STATES:
            raise TransactionRecoveryError("Transaction journal has an invalid state.")
        if not isinstance(payload.get("payload"), dict):
            raise TransactionRecoveryError("Transaction journal payload must be an object.")


def _sync_with_paths(data: dict, convert: Callable[[str], str]) -> dict:
    """Convert only the paths in a portable sync payload.

    Args:
        data (dict): Sync payload, with an ordered replacement list and staging roots.
        convert (Callable[[str], str]): Converts path names to or from their local absolute form.

    Returns:
        dict: Independent payload and replacement dictionaries, preserving publication evidence.
    """
    from pylizlib.core.os.snap.storage.journal.record import TransactionRecoveryError

    entries = data.get("entries")
    roots = data.get("staging_roots", [])
    path_keys = ("stage", "destination", "backup")
    if (
        not isinstance(entries, list)
        or any(not isinstance(entry, dict) or any(not isinstance(entry.get(key), str) for key in path_keys) for entry in entries)
        or not isinstance(roots, list)
        or any(not isinstance(root, str) for root in roots)
    ):
        raise TransactionRecoveryError("Sync journal paths are invalid.")
    return dict(
        data,
        entries=[dict(entry, **{key: convert(entry[key]) for key in path_keys}) for entry in entries],
        staging_roots=[convert(root) for root in roots],
    )
