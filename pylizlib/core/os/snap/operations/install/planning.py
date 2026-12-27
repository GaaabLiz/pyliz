"""Plan installation and prepare the copies before publication."""

import hashlib
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from pylizlib.core.data.gen import gen_random_string
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.snap.callbacks import MessageCallback, SnapshotPercentCallback, report_directory_progress
from pylizlib.core.os.snap.copy_strategy import SourceChangedError
from pylizlib.core.os.snap.domain import Snapshot, SnapshotInstallationPlan
from pylizlib.core.os.snap.integrity import SnapshotIntegrityError
from pylizlib.core.os.snap.storage.client_paths import mapped_paths_for
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.destinations import validate_destructive_destinations
from pylizlib.core.os.snap.storage.journal.models import ReplacementEntry
from pylizlib.core.os.snap.storage.tree import assert_no_symlinks, is_link_or_junction


@dataclass(frozen=True)
class InstallReplacement:
    """Paths for one association, chosen before staging begins.

    Attributes:
        install_loc (Path): Absolute lexical target of the installed association.
        staging_dir (Path): Generated sibling receiving the verified stored content.
        backup_dir (Path): Generated sibling retaining any previous target in replacement mode.
        folder_id (str): Stable association ID used by the journal and installation registry.
        had_original (bool): Whether the target existed at planning time.
    """

    install_loc: Path
    staging_dir: Path
    backup_dir: Path
    folder_id: str
    had_original: bool


def installation_plan_for(storage: SnapshotStorage, clear_destination: bool) -> SnapshotInstallationPlan:
    """Resolve and validate the native destinations and capture the confirmed metadata revision.

    Args:
        storage (SnapshotStorage): Snapshot layout, metadata and client settings for the installation.
        clear_destination (bool): Replace entire destination roots when True, or merge when False.

    Returns:
        SnapshotInstallationPlan: Validated destinations bound to the current metadata revision.
    """
    snapshot = storage.snapshot
    paths = mapped_paths_for(storage)
    validate_install_destinations(snapshot, storage.path_catalogue, storage.settings.backup_path, paths=paths)
    revision = hashlib.sha256(storage.metadata.read_bytes(storage.path_snapshot_json)).hexdigest() if paths is not None else None
    return build_installation_plan(snapshot, storage.path_catalogue, clear_destination, paths=paths, revision=revision)


def build_installation_plan(snapshot: Snapshot, catalogue_path: Path, clear_destination: bool, *, paths: dict[str, Path] | None = None, revision: str | None = None) -> SnapshotInstallationPlan:
    """Describe the association identities and paths shown for confirmation.

    Args:
        snapshot (Snapshot): Snapshot loaded under catalogue access.
        catalogue_path (Path): Catalogue containing the snapshot.
        clear_destination (bool): True for replacement, False for top-level merge.
        paths (dict[str, Path] | None): Validated per-client destinations, or None to use saved origin paths.
        revision (str | None): Metadata checksum captured with the per-client destination mapping.

    Returns:
        SnapshotInstallationPlan: Ordered paths bound to the selected catalogue, snapshot and mode.
    """
    return SnapshotInstallationPlan(
        catalogue_path,
        snapshot.id,
        tuple((association.folder_id, paths[association.folder_id] if paths is not None else Path(association.original_path).absolute()) for association in snapshot.directories),
        clear_destination,
        revision,
    )


def validate_install_destinations(snapshot: Snapshot, catalogue_path: Path, backup_path: Path | None, *, paths: dict[str, Path] | None = None) -> None:
    """Check that the current destinations can be used to install the snapshot.

    Args:
        snapshot (Snapshot): Persisted snapshot with its original OS and ordered associations.
        catalogue_path (Path): Catalogue root to keep outside the destinations.
        backup_path (Path | None): Configured backup directory to protect, even if automatic backups are disabled.
        paths (dict[str, Path] | None): Per-client destinations to validate, or None for saved origin paths.

    Returns:
        None: All paths pass installation checks. Missing destination folders are allowed.

    Raises:
        ValueError: A destination is unsafe or overlaps another destination, the catalogue or backups.
        RuntimeError: The snapshot was created on a different operating system.
        NotADirectoryError: An existing install destination is not a real directory.
    """
    destinations = validate_destructive_destinations(
        [(association.folder_id, association.original_path if paths is None else paths[association.folder_id]) for association in snapshot.directories],
        catalogue_path=catalogue_path,
        origin_os=snapshot.os_created if paths is None else None,
        operation="install snapshot",
        backup_path=backup_path,
    )
    for path in destinations:
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError(f"Install destination '{path}' exists but is not a real directory.")


def plan_install_replacements(snapshot: Snapshot, *, paths: dict[str, Path] | None = None) -> list[InstallReplacement]:
    """Choose the staging and backup names beside each installation target.

    Args:
        snapshot (Snapshot): Snapshot with validated association destinations.
        paths (dict[str, Path] | None): Per-client destinations keyed by folder ID, or None for saved origin paths.

    Returns:
        list[InstallReplacement]: Ordered target, staging, and backup paths checked for collisions.

    Raises:
        FileExistsError: A generated staging or backup name already exists.
    """
    replacements = []
    for association in snapshot.directories:
        install_location = Path(association.original_path).absolute() if paths is None else paths[association.folder_id]
        staging_dir = install_location.with_name(f"{install_location.name}_staging_{gen_random_string(6)}")
        backup_dir = install_location.with_name(f"{install_location.name}_bck_{gen_random_string(6)}")
        if staging_dir.exists() or staging_dir.is_symlink() or backup_dir.exists() or backup_dir.is_symlink():
            raise FileExistsError(f"Could not reserve installation staging names beside '{install_location}'.")
        try:
            install_location.lstat()
            had_original = True
        except FileNotFoundError:
            had_original = False
        replacements.append(InstallReplacement(install_location, staging_dir, backup_dir, association.folder_id, had_original))
    return replacements


def plan_install_merge_entries(replacements: list[InstallReplacement]) -> list[ReplacementEntry]:
    """Plan swaps for staged top-level entries and record the original spelling of collisions.

    Args:
        replacements (list[InstallReplacement]): Ordered associations with complete staging copies.

    Returns:
        list[ReplacementEntry]: Swap records in association order, sorted by staged name within each association.

    Raises:
        FileExistsError: A generated backup name already exists.
        SourceChangedError: A case-insensitive collision has no identifiable original name.
    """
    entries: list[ReplacementEntry] = []
    for replacement in replacements:
        live_root = replacement.install_loc
        live_names = {item.name for item in live_root.iterdir()} if live_root.is_dir() else set()
        for staged_item in sorted(replacement.staging_dir.iterdir()):
            destination = live_root / staged_item.name
            backup = destination.with_name(f"{destination.name}_bck_{gen_random_string(6)}")
            if backup.exists() or backup.is_symlink():
                raise FileExistsError(f"Could not reserve merge backup '{backup}'.")
            entry: ReplacementEntry = {
                "folder_id": replacement.folder_id,
                "stage": staged_item.as_posix(),
                "stage_root": replacement.staging_dir.as_posix(),
                "destination": destination.as_posix(),
                "backup": backup.as_posix(),
                "had_original": False,
                "merge_child": True,
            }
            try:
                live_stat = destination.lstat()
            except FileNotFoundError:
                pass
            else:
                entry["had_original"] = True
                if destination.name not in live_names:
                    aliases = [name for name in live_names if name.casefold() == destination.name.casefold() and os.path.samestat((live_root / name).lstat(), live_stat)]
                    if len(aliases) != 1:
                        raise SourceChangedError(f"Cannot determine the original name of merge destination '{destination}'.")
                    entry["original_name"] = aliases[0]
            entries.append(entry)
    return entries


def filter_unchanged_install_entries(entries: list[ReplacementEntry]) -> list[ReplacementEntry]:
    """Omit replacements whose current entry already matches the staged install exactly.

    Args:
        entries (list[ReplacementEntry]): Planned whole-root or merge-child replacements after staging.

    Returns:
        list[ReplacementEntry]: Entries that still need publication; existing directories are not retained as
            previous versions when their file bytes, entry names, permission modes and modification times match.
    """
    changed = []
    for entry in entries:
        if entry["had_original"] and not (isinstance(entry.get("original_name"), str) and entry["original_name"] != Path(entry["destination"]).name):
            if _same_install_entry(Path(entry["stage"]), Path(entry["destination"])):
                continue
        changed.append(entry)
    return changed


def _same_install_entry(first: Path, second: Path) -> bool:
    """Compare a staged and live tree without following links or trusting names alone.

    Args:
        first (Path): Staged entry copied from the snapshot.
        second (Path): Existing destination entry.

    Returns:
        bool: Whether both entries have equivalent type, mode and contents and remained stable while inspected.
    """
    try:
        first_info = first.lstat()
        second_info = second.lstat()
        if is_link_or_junction(first) or is_link_or_junction(second):
            return False
        first_type = stat.S_IFMT(first_info.st_mode)
        second_type = stat.S_IFMT(second_info.st_mode)
        if first_type != second_type or first_type not in (stat.S_IFDIR, stat.S_IFREG):
            return False
        if stat.S_IMODE(first_info.st_mode) != stat.S_IMODE(second_info.st_mode):
            return False
        if first_type == stat.S_IFREG:
            if first_info.st_size != second_info.st_size or first_info.st_mtime_ns != second_info.st_mtime_ns:
                return False
            return _same_install_file(first, second, first_info, second_info)
        if not _same_install_directory(first, second, first_info, second_info):
            return False
        return _same_observed_entry(first, first_info) and _same_observed_entry(second, second_info)
    except (OSError, ValueError):
        return False


def _same_install_directory(first: Path, second: Path, first_info: os.stat_result, second_info: os.stat_result) -> bool:
    """Compare directory names and recursively compare children.

    Args:
        first (Path): Staged directory.
        second (Path): Existing destination directory.
        first_info (os.stat_result): Initial staged directory observation.
        second_info (os.stat_result): Initial destination directory observation.

    Returns:
        bool: Whether both directories have the same direct names and stable equivalent children.
    """
    if not stat.S_ISDIR(first_info.st_mode) or not stat.S_ISDIR(second_info.st_mode):
        return False
    with os.scandir(first) as first_entries:
        first_names = sorted(entry.name for entry in first_entries)
    with os.scandir(second) as second_entries:
        second_names = sorted(entry.name for entry in second_entries)
    if first_names != second_names:
        return False
    for name in first_names:
        if not _same_install_entry(first / name, second / name):
            return False
    return _same_observation(first_info, first.lstat()) and _same_observation(second_info, second.lstat())


def _same_install_file(first: Path, second: Path, first_info: os.stat_result, second_info: os.stat_result) -> bool:
    """Compare regular file bytes through stable, no-follow descriptors.

    Args:
        first (Path): Staged regular file.
        second (Path): Existing destination regular file.
        first_info (os.stat_result): Initial staged file observation.
        second_info (os.stat_result): Initial destination file observation.

    Returns:
        bool: Whether contents match and both entries remain unchanged during the read.
    """
    if not stat.S_ISREG(first_info.st_mode) or not stat.S_ISREG(second_info.st_mode) or first_info.st_size != second_info.st_size:
        return False
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(first, flags), "rb") as first_stream, os.fdopen(os.open(second, flags), "rb") as second_stream:
        first_open = os.fstat(first_stream.fileno())
        second_open = os.fstat(second_stream.fileno())
        if not _same_observation(first_info, first_open) or not _same_observation(second_info, second_open):
            return False
        while True:
            first_chunk = first_stream.read(1024 * 1024)
            second_chunk = second_stream.read(1024 * 1024)
            if first_chunk != second_chunk:
                return False
            if not first_chunk:
                break
        return (
            _same_observation(first_open, os.fstat(first_stream.fileno()))
            and _same_observation(second_open, os.fstat(second_stream.fileno()))
            and _same_observation(first_open, first.lstat())
            and _same_observation(second_open, second.lstat())
        )


def _same_observed_entry(path: Path, expected: os.stat_result) -> bool:
    """Check that an entry still matches the stat observation used for comparison.

    Args:
        path (Path): Entry to inspect again.
        expected (os.stat_result): Observation captured before directory traversal.

    Returns:
        bool: Whether identity and relevant metadata are unchanged.
    """
    return _same_observation(expected, path.lstat())


def _same_observation(before: os.stat_result, after: os.stat_result) -> bool:
    """Compare identity and mutation-sensitive metadata from two stat observations.

    Args:
        before (os.stat_result): Initial observation.
        after (os.stat_result): Later observation.

    Returns:
        bool: Whether the entry stayed the same object with the same mode, size and timestamps.
    """
    if not os.path.samestat(before, after) or stat.S_IFMT(before.st_mode) != stat.S_IFMT(after.st_mode):
        return False
    if before.st_size != after.st_size or before.st_mtime_ns != after.st_mtime_ns:
        return False
    return os.name == "nt" or (before.st_mode == after.st_mode and before.st_ctime_ns == after.st_ctime_ns)


def build_install_journal_payload(replacements: list[InstallReplacement], staging_roots: list[Path], clear_destination: bool) -> dict:
    """Describe planned staging roots and any whole-directory swaps before copying.

    Args:
        replacements (list[InstallReplacement]): Ordered association replacement paths.
        staging_roots (list[Path]): Generated sibling roots owned by this installation.
        clear_destination (bool): True to record whole-directory swaps. Merge entries are planned after staging.

    Returns:
        dict: Prepared journal payload with staging roots, initial entries and destinations to register on commit.
    """
    payload = {
        "entries": [],
        "installation_id": uuid4().hex,
        "staging_roots": [path.as_posix() for path in staging_roots],
        "clear_destination": clear_destination,
        "installed_destinations": [{"folder_id": replacement.folder_id, "path": replacement.install_loc.as_posix()} for replacement in replacements],
    }
    if clear_destination:
        entries: list[ReplacementEntry] = [
            {
                "folder_id": replacement.folder_id,
                "stage": replacement.staging_dir.as_posix(),
                "stage_root": replacement.staging_dir.as_posix(),
                "destination": replacement.install_loc.as_posix(),
                "backup": replacement.backup_dir.as_posix(),
                "had_original": replacement.had_original,
            }
            for replacement in replacements
        ]
        payload["entries"] = entries
    return payload


def validate_install_sources(storage: SnapshotStorage) -> None:
    """Check stored source directories and whether their manifests permit installation.

    Args:
        storage (SnapshotStorage): Snapshot and layout from which the installer reads its copies.

    Returns:
        None: The sources can proceed to staging and content verification.

    Raises:
        FileNotFoundError: A stored association directory is missing.
        SnapshotIntegrityError: An association has no manifest and unverified installation is disabled.
    """
    for association in storage.snapshot.directories:
        source_dir = storage.child_path(association.directory_name)
        if not source_dir.exists() or not source_dir.is_dir():
            raise FileNotFoundError(f"Source directory '{source_dir}' does not exist inside the snapshot.")
        assert_no_symlinks(source_dir)
        if association.integrity_manifest is None:
            if not storage.settings.allow_unverified_legacy_snapshots:
                raise SnapshotIntegrityError(f"Snapshot association '{association.folder_id}' has no integrity manifest; refusing unverified installation.")
            logger.warning(
                "Snapshot association '%s' has no integrity manifest; content verification is unavailable.",
                association.folder_id,
            )


def stage_install_copies(
    storage: SnapshotStorage,
    replacements: list[InstallReplacement],
    directory_count: int,
    progress_callback: SnapshotPercentCallback | None,
    message_callback: MessageCallback | None,
) -> None:
    """Copy each stored association to staging with its expected manifest.

    Args:
        storage (SnapshotStorage): Stored sources and configured copy strategy.
        replacements (list[InstallReplacement]): Ordered staging directories paired with association IDs.
        directory_count (int): Association count used to weight aggregate progress.
        progress_callback (SnapshotPercentCallback | None): Observer for aggregate copy percentage.
        message_callback (MessageCallback | None): Status observer for the copy strategy.

    Returns:
        None: All staging copies can proceed to publication.

    Raises:
        SnapshotIntegrityError: A stored copy did not match its manifest.
        RuntimeError: Staging a copy failed, with the originating error retained as the cause.
    """
    associations = {association.folder_id: association for association in storage.snapshot.directories}
    for index, replacement in enumerate(replacements):
        association = associations[replacement.folder_id]
        source_dir = storage.child_path(association.directory_name)
        staging_dir = replacement.staging_dir

        def copy_progress(copied_bytes: int, total_bytes: int) -> None:
            """Report the current copy's contribution to installation progress.

            Args:
                copied_bytes (int): Bytes copied so far for the current directory.
                total_bytes (int): Total bytes reported by the copy strategy.

            Returns:
                None: The observer receives aggregate integer progress.
            """
            report_directory_progress(progress_callback, index, directory_count, copied_bytes, total_bytes)

        logger.info(f"Copying '{source_dir}' to staging '{staging_dir}'")
        try:
            assert_no_symlinks(source_dir)
            storage.settings.copy_strategy.copy_directory(
                source_dir,
                staging_dir,
                progress_callback=copy_progress if progress_callback else None,
                message_callback=message_callback,
                expected_manifest=association.integrity_manifest,
            )
            assert_no_symlinks(staging_dir)
        except SnapshotIntegrityError:
            if staging_dir.exists():
                shutil.rmtree(staging_dir)
            raise
        except Exception as error:
            if staging_dir.exists():
                shutil.rmtree(staging_dir)
            raise RuntimeError(f"Failed to copy to staging '{staging_dir}': {error}") from error
