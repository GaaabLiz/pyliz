"""Path mappings stored per snapshot and client, separate from portable metadata."""

import json
from collections.abc import Mapping
from pathlib import Path

from pylizlib.core.os.snap.serializer import SnapshotSerializer
from pylizlib.core.os.snap.storage.client_state import client_identity, client_state_root
from pylizlib.core.os.snap.storage.context import SnapshotStorage
from pylizlib.core.os.snap.storage.destinations import validate_backup_separation, validate_destructive_destinations
from pylizlib.core.os.snap.storage.paths import CLIENT_PATHS_DIRECTORY
from pylizlib.core.os.snap.storage.tree import is_link_or_junction


class ClientPaths:
    """Read or replace this client's path mapping under the catalogue lock.

    Attributes:
        storage (SnapshotStorage): Snapshot layout and settings used for this profile's map.
        directory (Path): Shared snapshot child directory containing client-specific mapping files.
        path (Path): Mapping file identified by this local profile's stable client ID.
    """

    def __init__(self, storage: SnapshotStorage):
        """Bind to the stored snapshot and this profile's mapping file.

        Args:
            storage (SnapshotStorage): Snapshot layout and settings for the mapping operation.

        Returns:
            None: The profile identity and mapping path are resolved.

        Raises:
            ValueError: No private client state directory is configured or the map directory is redirected.
        """
        self.storage = storage
        identifier = client_identity(storage.path_catalogue, storage.settings)
        if identifier is None:
            raise ValueError("Configure a client state directory before mapping local folders.")
        self.directory = storage.root_path() / CLIENT_PATHS_DIRECTORY
        if is_link_or_junction(self.directory):
            raise ValueError("The client paths directory cannot be redirected.")
        self.path = self.directory / f"{identifier}.json"

    def read(self) -> dict[str, Path]:
        """Get this client's mapped paths for currently active folder IDs.

        Returns:
            dict[str, Path]: Existing absolute mappings keyed by folder ID; absent mappings are omitted.

        Raises:
            ValueError: The persisted mapping is malformed or contains a relative path.
        """
        try:
            values = json.loads(SnapshotSerializer.read_text(self.path))
        except FileNotFoundError:
            return {}
        if not isinstance(values, dict) or any(not isinstance(value, str) or not Path(value).is_absolute() for value in values.values()):
            raise ValueError("Invalid snapshot client paths.")
        return {folder.folder_id: Path(values[folder.folder_id]) for folder in self.storage.snapshot.directories if folder.folder_id in values}

    def require_all(self) -> dict[str, Path]:
        """Resolve every active association or fail before touching local folders.

        Returns:
            dict[str, Path]: Complete validated destinations keyed by folder ID.

        Raises:
            ValueError: Any association lacks a mapping or destinations overlap protected storage.
        """
        paths = self.read()
        missing = [folder.folder_id for folder in self.storage.snapshot.directories if folder.folder_id not in paths]
        if missing:
            raise ValueError(f"Configure local paths for snapshot folders: {', '.join(missing)}.")
        validate_backup_separation(paths.values(), client_state_root(self.storage.path_catalogue, self.storage.settings))
        return paths

    def write(self, paths: Mapping[str, Path], *, staging_root: Path | None = None) -> None:
        """Validate and atomically replace this client's mapping.

        Args:
            paths (Mapping[str, Path]): Absolute destinations keyed by known folder IDs.
            staging_root (Path | None): Optional transaction root used to stage the mapping with snapshot metadata.

        Returns:
            None: The serialized mapping is published at the selected root.

        Raises:
            ValueError: A key, destination, or protected-storage relationship is invalid.
        """
        unknown = paths.keys() - {folder.folder_id for folder in self.storage.snapshot.directories}
        if unknown or any(not Path(path).is_absolute() for path in paths.values()):
            raise ValueError("Map known snapshot folder IDs to absolute local paths.")
        validate_destructive_destinations(
            paths.items(),
            catalogue_path=self.storage.path_catalogue,
            origin_os=None,
            operation="map local folders",
            backup_path=self.storage.settings.backup_path,
        )
        validate_backup_separation(paths.values(), client_state_root(self.storage.path_catalogue, self.storage.settings))
        directory = self.directory if staging_root is None else staging_root / CLIENT_PATHS_DIRECTORY
        directory.mkdir(exist_ok=True)
        SnapshotSerializer.write_text(directory / self.path.name, json.dumps({key: str(path) for key, path in paths.items()}, ensure_ascii=False))


def mapped_paths_for(storage: SnapshotStorage) -> dict[str, Path] | None:
    """Resolve configured client paths, or indicate legacy origin-path behavior.

    Args:
        storage (SnapshotStorage): Snapshot layout and client settings for the operation.

    Returns:
        dict[str, Path] | None: Complete local mappings, or None when legacy origin paths apply.

    Raises:
        ValueError: A configured mapping is incomplete or has unsafe destinations.
    """
    if storage.settings.client_state_directory is None:
        return None
    paths = ClientPaths(storage).require_all()
    validate_destructive_destinations(
        paths.items(),
        catalogue_path=storage.path_catalogue,
        origin_os=None,
        operation="use mapped local folders",
        backup_path=storage.settings.backup_path,
    )
    return paths
