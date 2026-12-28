"""Single-pass copying with content fingerprints."""

import hashlib
import shutil
from pathlib import Path


def copy_file_with_sha256(src: str | Path, dst: str | Path, *, follow_symlinks: bool = True) -> tuple[int, str]:
    """Create a new file, hashing the copied bytes, then copy stat metadata.

    The caller validates source links and owns cleanup of incomplete files.

    Args:
        src (str | Path): Readable source.
        dst (str | Path): Absent destination.
        follow_symlinks (bool): Passed to copystat for metadata only.

    Returns:
        tuple[int, str]: Byte count and hexadecimal SHA-256 digest.

    Raises:
        OSError: If creation, streaming or metadata copying fails.
    """
    digest = hashlib.sha256()
    file_size = 0
    with open(src, "rb") as source_file, open(dst, "xb") as destination_file:
        for chunk in iter(lambda: source_file.read(1024 * 1024), b""):
            destination_file.write(chunk)
            digest.update(chunk)
            file_size += len(chunk)
    shutil.copystat(src, dst, follow_symlinks=follow_symlinks)
    return file_size, digest.hexdigest()
