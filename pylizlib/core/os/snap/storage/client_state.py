"""Client-private state and stable catalogue/profile identities."""

from pathlib import Path
from uuid import UUID, uuid4

from pylizlib.core.os.snap.domain import SnapshotSettings
from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.coordination import catalogue_access


def stable_identity(path: Path) -> str:
    """Load or publish a canonical UUID while holding the directory's lock.

    Args:
        path (Path): File that stores the canonical UUID text.

    Returns:
        str: Lowercase, hyphen-free UUID string persisted at ``path``.

    Raises:
        ValueError: The stored identifier is not a canonical UUID.
    """
    try:
        identifier = SnapshotSerializer.read_text(path)
    except FileNotFoundError:
        identifier = uuid4().hex
        SnapshotSerializer.write_text(path, identifier)
    if identifier != UUID(identifier).hex:
        raise ValueError(f"Invalid identity format in '{path.name}'.")
    return identifier


def client_state_root(path_catalogue: Path, settings: SnapshotSettings) -> Path | None:
    """Return the configured private state directory after containment checks.

    Args:
        path_catalogue (Path): Catalogue root that must remain separate from client state.
        settings (SnapshotSettings): Settings supplying the optional profile-local state directory.

    Returns:
        Path | None: Resolved private state path, or None when client-local state is disabled.

    Raises:
        ValueError: The configured state path is relative or overlaps the catalogue.
    """
    if settings.client_state_directory is None:
        return None
    state = Path(settings.client_state_directory)
    if not state.is_absolute():
        raise ValueError("The client state directory must be absolute.")
    catalogue = path_catalogue.resolve()
    state = state.resolve()
    if state.is_relative_to(catalogue) or catalogue.is_relative_to(state):
        raise ValueError("The client state directory must be separate from the catalogue.")
    return state


def client_identity(path_catalogue: Path, settings: SnapshotSettings) -> str | None:
    """Load the ID persisted in the local profile, creating it on first use.

    Args:
        path_catalogue (Path): Catalogue associated with the profile state.
        settings (SnapshotSettings): Settings supplying the optional private state directory.

    Returns:
        str | None: Stable client UUID string, or None if local client state is disabled.
    """
    state = client_state_root(path_catalogue, settings)
    if state is None:
        return None
    with catalogue_access(state):
        return stable_identity(state / ".pyliz_client_id")


def local_transaction_scope(path_catalogue: Path, settings: SnapshotSettings, snapshot_id: str) -> Path | None:
    """Return a private journal scope for the snapshot within this catalogue.

    Args:
        path_catalogue (Path): Shared catalogue whose UUID namespaces the local journal.
        settings (SnapshotSettings): Settings supplying the private profile state directory.
        snapshot_id (str): Snapshot ID used to select its transaction scope.

    Returns:
        Path | None: Local transaction directory, or None when local state is disabled.

    Raises:
        ValueError: The snapshot ID is unsafe or the transaction scope is redirected.
    """
    from pylizlib.core.os.snap.domain import validate_directory_component
    from pylizlib.core.os.snap.storage.paths import CATALOGUE_ID_FILENAME

    root = client_state_root(path_catalogue, settings)
    if root is None:
        return None
    catalogue_id = stable_identity(path_catalogue.resolve() / CATALOGUE_ID_FILENAME)
    scope = root / "catalogues" / catalogue_id / "transactions" / validate_directory_component(snapshot_id, "Snapshot ID")
    if scope.resolve() != scope:
        raise ValueError("The client transaction directory cannot be redirected.")
    return scope


def local_restore_scope(path_catalogue: Path, settings: SnapshotSettings) -> Path | None:
    """Return a separate private scope for archive restores affecting only local folders.

    Args:
        path_catalogue (Path): Shared catalogue whose UUID namespaces the local journal.
        settings (SnapshotSettings): Settings supplying the private profile state directory.

    Returns:
        Path | None: Local associated-restore directory, or None when local state is disabled.

    Raises:
        ValueError: The restore scope is redirected or conflicts with an unsafe snapshot ID.
    """
    scope = local_transaction_scope(path_catalogue, settings, "restore")
    if scope is None:
        return None
    restores = scope.parent.parent / "associated-restores"
    if restores.resolve() != restores:
        raise ValueError("The client restore directory cannot be redirected.")
    return restores
