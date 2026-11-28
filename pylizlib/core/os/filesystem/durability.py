"""Directory-entry flushing and rename ordering on supported platforms."""

import ctypes
import errno
import os
import sys
from collections.abc import Callable
from functools import cache
from pathlib import Path

from pylizlib.core.log.pylizLogger import logger

_UNSUPPORTED_DIRECTORY_SYNC = {errno.EBADF, errno.EINVAL, getattr(errno, "ENOTSUP", errno.EINVAL), getattr(errno, "EOPNOTSUPP", errno.EINVAL)}


def sync_directory(path: Path) -> bool:
    """Request a directory-entry flush, returning False when unsupported.

    Args:
        path (Path): Directory to open read-only and flush on supported platforms.

    Returns:
        bool: True after successful fsync; False on Windows or unsupported backends.

    Raises:
        OSError: If a supported open, sync or close operation fails.
    """
    if os.name == "nt" or not getattr(os, "O_DIRECTORY", 0):
        return False
    flags = os.O_RDONLY | os.O_DIRECTORY
    try:
        descriptor = os.open(path, flags)
    except OSError as error:
        if error.errno in _UNSUPPORTED_DIRECTORY_SYNC:
            return False
        raise
    try:
        try:
            os.fsync(descriptor)
        except OSError as error:
            if error.errno in _UNSUPPORTED_DIRECTORY_SYNC:
                return False
            raise
        return True
    finally:
        os.close(descriptor)


@cache
def _exclusive_renamer() -> Callable[[bytes, bytes], int] | None:
    """Bind the POSIX native rename that refuses to overwrite an existing entry.

    Returns:
        Callable[[bytes, bytes], int] | None: Native call returning zero on success, or None if unavailable.
    """
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename = getattr(libc, "renamex_np", None)
        if rename is not None:
            rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
            return lambda source, destination: rename(source, destination, 0x4)  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        rename = getattr(libc, "renameat2", None)
        if rename is not None:
            rename.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint)
            return lambda source, destination: rename(-100, source, -100, destination, 1)  # AT_FDCWD, RENAME_NOREPLACE
    return None


def rename_and_sync(source: Path, destination: Path, *, exclusive: bool = False) -> None:
    """Rename one transaction entry and flush both affected parent directories.

    Directory fsync orders filesystem namespace changes before a later journal
    state can be considered durable. Some platforms and remote filesystems do
    not support it; those environments retain atomic rename semantics but
    cannot confirm server-side persistence.

    Args:
        source (Path): Entry to move without following a leaf link.
        destination (Path): Target name.
        exclusive (bool): Refuse to overwrite an existing target atomically. If the filesystem lacks support
            for exclusive rename, report the error without attempting a replacing rename.

    Returns:
        None: After rename and both distinct parent sync attempts.

    Raises:
        OSError: If rename or a supported flush fails; a flush failure may occur after the new name is already
            visible.
    """
    source = Path(source)
    destination = Path(destination)
    if exclusive and os.name != "nt":
        rename = _exclusive_renamer()
        if rename is None:
            raise OSError(errno.ENOTSUP, "Exclusive rename is unavailable", source, None, destination)
        source_name, destination_name = os.fsencode(source), os.fsencode(destination)
        if b"\0" in source_name or b"\0" in destination_name:
            raise ValueError("Rename paths cannot contain a null byte.")
        if rename(source_name, destination_name) != 0:
            code = ctypes.get_errno()
            raise OSError(code, os.strerror(code), source, None, destination)
    else:
        source.rename(destination)
    parents = {source.parent, destination.parent}
    for parent in parents:
        if not sync_directory(parent):
            logger.warning(f"Directory-entry durability is unavailable for transaction path '{parent}'.")
