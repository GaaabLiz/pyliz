"""Historical interface for snapshot destination validation."""

from collections.abc import Iterable
from pathlib import Path

from pylizlib.core.os.paths.safety import is_critical_system_path
from pylizlib.core.os.snap.storage.destinations import validate_associations_outside_backups as validate_associations_outside_backups
from pylizlib.core.os.snap.storage.destinations import validate_backup_separation as validate_backup_separation
from pylizlib.core.os.snap.storage.destinations import validate_destructive_destinations as _validate_destructive_destinations


def validate_destructive_destinations(
    destinations: Iterable[tuple[str, str | Path]],
    *,
    catalogue_path: Path,
    origin_os: str | None,
    operation: str,
    backup_path: Path | None = None,
    archive_path: Path | None = None,
) -> list[Path]:
    """Validate origin OS, critical paths, overlap and linked path components.

    Returns lexical absolute paths in input order. Resolved paths are used
    for safety comparisons, while the returned lexical paths preserve the
    filesystem entry that the caller intends to replace or remove.

    Args:
        destinations (Iterable[tuple[str, str | Path]]): Iterable of (association identity, target path) pairs,
            checked for OS, critical paths and overlaps.
        catalogue_path (Path): Catalogue directory containing snapshot ID subdirectories.
        origin_os (str | None): Originating OS label to compare with platform.system(); None omits that
            compatibility check.
        operation (str): Operation name selecting recovery policy or identifying the operation in diagnostics.
        backup_path (Path | None): Configured backup directory that must remain separate from the destinations.
        archive_path (Path | None): Input archive that must remain outside the destinations.

    Returns:
        list[Path]: Absolute lexical destination paths in input order, after OS, critical-path, catalogue and
            pairwise-overlap and link-component checks. Parent components are retained for subsequent I/O.

    Raises:
        RuntimeError: The requested operation cannot complete; a wrapped failure retains its original cause where
            documented.
        ValueError: A value, path, resource limit or metadata field violates the validation rules described above.
    """
    return _validate_destructive_destinations(
        destinations,
        catalogue_path=catalogue_path,
        origin_os=origin_os,
        operation=operation,
        backup_path=backup_path,
        archive_path=archive_path,
        critical_path_check=is_critical_system_path,
    )
