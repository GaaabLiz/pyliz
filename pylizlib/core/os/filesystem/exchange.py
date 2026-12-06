"""Publish a replacement without ever unbinding its destination name."""

import ctypes
import errno
import os
import sys
from pathlib import Path


def exchange_file(target: Path, replacement: Path, previous: Path) -> None:
    """Atomically install the replacement and retain the original directory entry.

    On POSIX the replacement also serves as the previous-version pathname.
    Filesystems without a supported atomic primitive fail with the target intact.

    Args:
        target (Path): Existing destination entry.
        replacement (Path): Staged replacement.
        previous (Path): Location at which to retain the original entry.

    Returns:
        None: The exchange completed.
    """
    if os.name == "nt":
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        replace = kernel.ReplaceFileW
        replace.argtypes = (
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        replace.restype = ctypes.c_int
        if not replace(str(target), str(replacement), str(previous), 0, None, None):
            raise ctypes.WinError(ctypes.get_last_error())
        return

    if replacement != previous:
        raise ValueError("POSIX exchange requires the replacement to be staged at the backup path.")
    libc = ctypes.CDLL(None, use_errno=True)
    source, destination = os.fsencode(target), os.fsencode(replacement)
    if sys.platform == "darwin" and hasattr(libc, "renamex_np"):
        rename = libc.renamex_np
        rename.argtypes = (ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint)
        result = rename(source, destination, 0x2)  # RENAME_SWAP
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        rename = libc.renameat2
        rename.argtypes = (
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_int,
            ctypes.c_char_p,
            ctypes.c_uint,
        )
        result = rename(-100, source, -100, destination, 0x2)  # RENAME_EXCHANGE
    else:
        raise OSError(errno.ENOTSUP, "Atomic file exchange is unavailable", str(target))
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(target))
