"""Plan installation destinations and the paths used for staged publication."""

import os
import stat
from dataclasses import dataclass
from pathlib import Path

from pylizlib.core.data.gen import gen_random_string
from pylizlib.core.os.snap.copy_strategy import SourceChangedError
from pylizlib.core.os.snap.domain import Snapshot, SnapshotInstallationPlan
from pylizlib.core.os.snap.storage.recovery.models import ReplacementEntry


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


def build_installation_plan(snapshot: Snapshot, catalogue_path: Path, clear_destination: bool) -> SnapshotInstallationPlan:
    """Describe the association identities and paths shown for confirmation.

    Args:
        snapshot (Snapshot): Snapshot loaded under catalogue access.
        catalogue_path (Path): Catalogue containing the snapshot.
        clear_destination (bool): True for replacement, False for top-level merge.

    Returns:
        SnapshotInstallationPlan: Ordered paths bound to the selected catalogue, snapshot and mode.
    """
    return SnapshotInstallationPlan(
        catalogue_path,
        snapshot.id,
        tuple((association.folder_id, Path(association.original_path).absolute()) for association in snapshot.directories),
        clear_destination,
    )


def validate_existing_install_targets(snapshot: Snapshot) -> None:
    """Require every existing install destination to be a real directory.

    Args:
        snapshot (Snapshot): Snapshot whose association destinations are being inspected.

    Returns:
        None: Existing destinations are directories. Missing destinations can be installed.

    Raises:
        NotADirectoryError: An existing install destination is not a real directory.
    """
    for association in snapshot.directories:
        path = Path(association.original_path)
        try:
            mode = path.lstat().st_mode
        except FileNotFoundError:
            continue
        if not stat.S_ISDIR(mode):
            raise NotADirectoryError(f"Install destination '{path}' exists but is not a real directory.")


def plan_install_replacements(snapshot: Snapshot) -> list[InstallReplacement]:
    """Choose the staging and backup names beside each installation target.

    Args:
        snapshot (Snapshot): Snapshot with validated association destinations.

    Returns:
        list[InstallReplacement]: Ordered target, staging, and backup paths checked for collisions.

    Raises:
        FileExistsError: A generated staging or backup name already exists.
    """
    replacements = []
    for association in snapshot.directories:
        install_location = Path(association.original_path).absolute()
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
