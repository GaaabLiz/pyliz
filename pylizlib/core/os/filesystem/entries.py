"""Inspect and remove named filesystem entries without following root links."""

import os
import shutil
import stat
from pathlib import Path

from pylizlib.core.os.filesystem.tree import is_link_or_junction


def entry_exists(path: Path) -> bool:
    """Check for an entry without following a dangling symbolic link.

    Args:
        path (Path): Native entry to inspect with lstat.

    Returns:
        bool: False only for FileNotFoundError; dangling links count as present.

    Raises:
        OSError: If lstat fails for a reason other than absence.
    """
    try:
        path.lstat()
        return True
    except FileNotFoundError:
        return False


def remove_entry(path: Path) -> None:
    """Remove a named entry without following a link or junction at its root.

    Args:
        path (Path): File, link or directory to delete; absence is accepted.

    Returns:
        None: After unlink/rmtree, or when the entry was already absent.

    Raises:
        OSError: If inspecting or removing an existing entry fails.
    """
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return
    if stat.S_ISDIR(mode) and not is_link_or_junction(path):
        shutil.rmtree(path)
    else:
        path.unlink()


def is_hidden_entry(path: Path, info: os.stat_result | None = None) -> bool:
    """Detect dot-prefixed and platform-hidden entries without following links.

    Args:
        path (Path): Filesystem entry to inspect.
        info (os.stat_result | None): Non-following metadata already collected by strict traversal.

    Returns:
        bool: Whether the entry uses a platform convention for hidden files or folders.
    """
    if path.name.startswith("."):
        return True
    if info is None:
        if not hasattr(stat, "UF_HIDDEN") and not hasattr(stat, "FILE_ATTRIBUTE_HIDDEN"):
            return False
        try:
            info = path.lstat()
        except OSError:
            return False

    hidden_attribute = getattr(stat, "FILE_ATTRIBUTE_HIDDEN", 0x2)
    if getattr(info, "st_file_attributes", 0) & hidden_attribute:
        return True
    hidden_flag = getattr(stat, "UF_HIDDEN", 0)
    return bool(hidden_flag and getattr(info, "st_flags", 0) & hidden_flag)
