"""Checked reads of regular files."""

import os
import stat
from pathlib import Path

from pylizlib.core.os.filesystem.atomic import AtomicFile
from pylizlib.core.os.paths.safety import assert_no_link_components


def read_stable_bytes(path: Path) -> bytes:
    """Read a complete checked regular file without following links.

    Args:
        path (Path): File below a validated root.

    Returns:
        bytes: Complete file contents.

    Raises:
        ValueError: The path is linked or is not a regular file.
        OSError: The file cannot be read or changes while it is being read.
    """
    assert_no_link_components(path)
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(AtomicFile.open_file(path, flags), "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"File '{path}' is not a regular file.")
        contents = stream.read()
        after = os.fstat(stream.fileno())
        before_state = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns, before.st_ctime_ns)
        after_state = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns, after.st_ctime_ns)
        if before_state != after_state or len(contents) != after.st_size:
            raise OSError(f"File '{path}' changed during comparison.")
    return contents
