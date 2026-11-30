"""Build plans for snapshot installation."""

from pathlib import Path

from pylizlib.core.os.snap.domain import Snapshot, SnapshotInstallationPlan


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
