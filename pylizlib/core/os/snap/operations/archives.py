"""Historical entry points and the public incomplete-backup error."""


class SnapshotIncompleteError(ValueError):
    """Raised when an associated-directory backup or restore is incomplete.

    ``missing_folders`` contains original paths that could not be backed up or
    restored. ``unexpected_entries`` contains top-level archive entries that
    do not match any association in the snapshot metadata.

    Attributes:
        operation (str): Operation name selecting recovery policy or identifying the operation in diagnostics.
        missing_folders (list): Original association paths missing or unreadable as directories; copied into the
            exception list.
        unexpected_entries (list): Unexpected top-level archive names; copied into the exception list.
    """

    def __init__(self, operation: str, missing_folders=(), unexpected_entries=()):
        """Store precise missing and unexpected entries for programmatic callers.

        Args:
            operation (str): Operation name selecting recovery policy or identifying the operation in diagnostics.
            missing_folders (Iterable[str]): Original association paths missing or unreadable as directories; copied
                into the exception list.
            unexpected_entries (Iterable[str]): Unexpected top-level archive names; copied into the exception list.

        Returns:
            None: No return value.
        """
        self.operation = operation
        self.missing_folders = list(missing_folders)
        self.unexpected_entries = list(unexpected_entries)
        details = []
        if self.missing_folders:
            details.append("missing folders: " + ", ".join(self.missing_folders))
        if self.unexpected_entries:
            details.append("unexpected entries: " + ", ".join(self.unexpected_entries))
        super().__init__(f"{operation} is incomplete ({'; '.join(details)}).")


def __getattr__(name: str):
    """Resolve historical service imports after loading their public exception.

    Args:
        name (str): Attribute requested from this compatibility module.

    Returns:
        type: The original service or lookup contract.

    Raises:
        AttributeError: The module has no such attribute.
    """
    if name in {"CatalogueBackupService", "SnapshotArchiveService", "SnapshotLookup"}:
        from pylizlib.core.os.snap.operations.backup import service

        return getattr(service, name)
    raise AttributeError(f"Module {__name__!r} has no attribute {name!r}")
