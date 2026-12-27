"""Read an entry's creation timestamp without following its final component."""

import ctypes
import os
import struct
import sys
from pathlib import Path

_STATX_BTIME = 0x0800


def birthtime_ns(path: Path, info: os.stat_result) -> int | None:
    """Return a creation timestamp when the filesystem exposes one.

    Args:
        path (Path): Entry observed without following its final component.
        info (os.stat_result): Metadata from the existing observation.

    Returns:
        int | None: Nanoseconds since the epoch, or None when unsupported.
    """
    native = getattr(info, "st_birthtime_ns", None)
    if native is not None or sys.platform != "linux":
        return native

    libc = ctypes.CDLL(None, use_errno=True)
    statx = getattr(libc, "statx", None)
    if statx is None:
        return None

    # Linux's statx ABI is 256 bytes. stx_btime starts at byte 80.
    result = ctypes.create_string_buffer(256)
    if statx(-100, os.fsencode(path), 0x100, _STATX_BTIME, ctypes.byref(result)) != 0:
        return None
    mask = struct.unpack_from("=I", result)[0]
    if not mask & _STATX_BTIME:
        return None
    seconds, nanoseconds = struct.unpack_from("=qI", result, 80)
    return seconds * 1_000_000_000 + nanoseconds
