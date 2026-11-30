"""Compose snapshot configurations from application fields and source paths."""

from collections.abc import Mapping, Sequence
from pathlib import Path

from pylizlib.core.data.gen import gen_random_string
from pylizlib.core.os.paths.identity import same_filesystem_entry
from pylizlib.core.os.snap.domain import SnapDirAssociation, SnapEditAction, SnapEditType, Snapshot
from pylizlib.core.os.snap.storage.original_paths import normalize_original_path


def build_snapshot(
    *,
    snap_id: str,
    name: str,
    desc: str,
    author: str,
    tags: list[str] | None,
    data: Mapping[str, str] | None,
    directory_paths: Sequence[str | Path],
    folder_id_length: int,
) -> Snapshot:
    """Build the model for a new capture from catalogue input fields.

    Args:
        snap_id (str): Caller-supplied catalogue ID.
        name (str): Display name.
        desc (str): Display description.
        author (str): Snapshot author.
        tags (list[str] | None): Initial tags, copied when supplied.
        data (Mapping[str, str] | None): Initial custom metadata, copied when supplied.
        directory_paths (Sequence[str | Path]): Source directories in capture order.
        folder_id_length (int): Configured ID length for the new associations.

    Returns:
        Snapshot: Validated model ready to capture its source directories.
    """
    return Snapshot(
        id=snap_id,
        name=name,
        desc=desc,
        author=author,
        tags=tags.copy() if tags is not None else [],
        data=dict(data) if data is not None else {},
        directories=build_associations(directory_paths, folder_id_length),
    )


def build_associations(
    directory_paths: Sequence[str | Path],
    folder_id_length: int,
    existing: Sequence[SnapDirAssociation] = (),
) -> list[SnapDirAssociation]:
    """Build ordered associations from paths, reusing retained association metadata.

    Args:
        directory_paths (Sequence[str | Path]): Complete ordered list of source paths.
        folder_id_length (int): Configured ID length for new associations.
        existing (Sequence[SnapDirAssociation]): Associations from an independent clone, available for reuse.

    Returns:
        list[SnapDirAssociation]: Ordered associations with zero-based indexes.

    Raises:
        ValueError: A path is invalid, duplicated or matches multiple existing associations.
    """
    if isinstance(directory_paths, str):
        raise TypeError("directory_paths must be a sequence of paths, not a single string.")
    used_ids = {association.folder_id for association in existing}
    associations: list[SnapDirAssociation] = []
    for index, path in enumerate(directory_paths):
        original_path = normalize_original_path(str(path) if isinstance(path, Path) else path)
        if any(same_filesystem_entry(original_path, association.original_path) for association in associations):
            raise ValueError(f"Duplicate snapshot directory: '{original_path}'.")
        matches = [association for association in existing if same_filesystem_entry(original_path, association.original_path)]
        if len(matches) > 1:
            raise ValueError(f"Snapshot directory '{original_path}' matches multiple existing associations.")
        if matches:
            association = matches[0]
            association.index = index
        else:
            folder_id = _new_folder_id(folder_id_length, used_ids)
            association = SnapDirAssociation(index=index, original_path=original_path, folder_id=folder_id)
            used_ids.add(folder_id)
        associations.append(association)
    return associations


def _new_folder_id(length: int, used_ids: set[str]) -> str:
    """Allocate an ID without reusing one from the original or new configuration.

    Args:
        length (int): Positive length of the generated ID.
        used_ids (set[str]): IDs reserved within this snapshot, including removed associations.

    Returns:
        str: A generated ID outside the reserved set.

    Raises:
        ValueError: The configured length is invalid.
        RuntimeError: No free ID was found within the retry limit.
    """
    if type(length) is not int or length < 1:
        raise ValueError("SnapshotSettings.folder_id_length must be a positive integer.")
    for _ in range(100):
        folder_id = gen_random_string(length)
        if folder_id not in used_ids:
            return folder_id
    raise RuntimeError("Could not allocate a unique folder ID. Increase SnapshotSettings.folder_id_length.")


def configure_snapshot(
    snapshot: Snapshot,
    folder_id_length: int,
    *,
    name: str | None,
    desc: str | None,
    tags: list[str] | None,
    directory_paths: Sequence[str | Path] | None,
    data_updates: Mapping[str, str] | None,
    data_remove: Sequence[str],
    expected_snapshot: Snapshot | None = None,
) -> Snapshot:
    """Check the requested fields and apply them to a clone of the stored snapshot.

    Args:
        snapshot (Snapshot): Current stored snapshot.
        folder_id_length (int): Configured ID length for newly associated directories.
        name (str | None): New display name, or None to preserve it.
        desc (str | None): New description, or None to preserve it.
        tags (list[str] | None): Replacement tags, or None to preserve them.
        directory_paths (Sequence[str | Path] | None): Replacement ordered paths, or None to preserve them.
        data_updates (Mapping[str, str] | None): Custom values to add or replace.
        data_remove (Sequence[str]): Custom keys to remove before applying updates.
        expected_snapshot (Snapshot | None): Values shown when the edit was prepared, if confirmation is required.

    Returns:
        Snapshot: Validated desired model, independent of the stored model.

    Raises:
        ValueError: A requested field changed after confirmation or the proposed configuration is invalid.
    """
    if expected_snapshot is not None:
        check_confirmed_edit(
            snapshot,
            expected_snapshot,
            name=name,
            desc=desc,
            tags=tags,
            directory_paths=directory_paths,
            data_updates=data_updates,
            data_remove=data_remove,
        )

    updated = snapshot.clone()
    if name is not None:
        updated.name = name
    if desc is not None:
        updated.desc = desc
    if tags is not None:
        updated.tags = tags.copy()
    if directory_paths is not None:
        updated.directories = build_associations(directory_paths, folder_id_length, updated.directories)
    if isinstance(data_remove, str):
        raise TypeError("data_remove must be a sequence of keys, not a single string.")
    for key in data_remove:
        updated.remove_data_item(key)
    if data_updates is not None:
        updated.data.update(data_updates)
    updated.validate()
    return updated


def check_confirmed_edit(
    current: Snapshot,
    expected: Snapshot,
    *,
    name: str | None,
    desc: str | None,
    tags: list[str] | None,
    directory_paths: Sequence[str | Path] | None,
    data_updates: Mapping[str, str] | None,
    data_remove: Sequence[str],
) -> None:
    """Reject fields changed since the user opened the edit form.

    Args:
        current (Snapshot): Metadata reread under exclusive catalogue access.
        expected (Snapshot): Original values displayed by the caller.
        name (str | None): Proposed name when edited.
        desc (str | None): Proposed description when edited.
        tags (list[str] | None): Proposed tags when edited.
        directory_paths (Sequence[str | Path] | None): Proposed source directories when edited.
        data_updates (Mapping[str, str] | None): Proposed custom values when edited.
        data_remove (Sequence[str]): Custom keys the caller removed.

    Returns:
        None: The requested fields can be updated without overwriting another edit.

    Raises:
        ValueError: Another operation changed a field being edited.
    """
    conflict = "This snapshot changed in another instance. Reopen it and try again."
    for field, value in (("name", name), ("desc", desc)):
        if value is not None and getattr(current, field) not in (getattr(expected, field), value):
            raise ValueError(conflict)
    if tags is not None and set(current.tags) not in (set(expected.tags), set(tags)):
        raise ValueError(conflict)
    if any(current.data.get(key) not in (expected.data.get(key), value) for key, value in (data_updates or {}).items()):
        raise ValueError(conflict)
    if any(key in current.data and current.data[key] != expected.data.get(key) for key in data_remove):
        raise ValueError(conflict)
    if directory_paths is not None:
        before = [(item.folder_id, item.original_path) for item in expected.directories]
        actual = [(item.folder_id, item.original_path) for item in current.directories]
        if actual != before:
            raise ValueError(conflict)


def get_edits_between_snapshots(old: Snapshot, new: Snapshot) -> list[SnapEditAction]:
    """Compares associations by stable folder_id and generates add/remove/rename actions
    required to transform the old snapshot into the new one.

    Args:
        old (Snapshot): The original Snapshot object.
        new (Snapshot): The updated Snapshot object.

    Returns:
        list[SnapEditAction]: A list of SnapEditAction objects representing the changes.

    Raises:
        ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
    """
    edits: list[SnapEditAction] = []

    # Paths are not identities: distinct associations may share a source, and
    # one source may have multiple spellings on case-insensitive or aliased filesystems.
    old_by_id = {assoc.folder_id: assoc for assoc in old.directories}
    new_by_id = {assoc.folder_id: assoc for assoc in new.directories}
    if len(old_by_id) != len(old.directories) or len(new_by_id) != len(new.directories):
        raise ValueError("Snapshot associations must have unique folder IDs.")

    for assoc in new.directories:
        if assoc.folder_id not in old_by_id:
            edits.append(SnapEditAction(action_type=SnapEditType.ADD_DIR, new_path=assoc.original_path, folder_id=assoc.folder_id))

    for assoc in old.directories:
        if assoc.folder_id in new_by_id:
            continue
        edits.append(
            SnapEditAction(
                action_type=SnapEditType.REMOVE_DIR,
                folder_id_to_remove=assoc.folder_id,
                directory_name_to_remove=assoc.directory_name,
                folder_id=assoc.folder_id,
            )
        )

    for old_assoc in old.directories:
        new_assoc = new_by_id.get(old_assoc.folder_id)
        if new_assoc is None:
            continue
        if old_assoc.directory_name != new_assoc.directory_name:
            edits.append(
                SnapEditAction(
                    action_type=SnapEditType.RENAME_DIR,
                    old_directory_name=old_assoc.directory_name,
                    new_directory_name=new_assoc.directory_name,
                    folder_id=old_assoc.folder_id,
                )
            )

    return edits
