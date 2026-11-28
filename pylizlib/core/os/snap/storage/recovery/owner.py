"""Identify the computer entitled to recover transactions against local folders."""

import ctypes
import hashlib
import sys
from functools import cache
from pathlib import Path


def _macos_host_id() -> str:
    """Read the hardware UUID without reporting the raw identifier.

    Returns:
        str: Hexadecimal host UUID.

    Raises:
        OSError: The platform could not read its hardware UUID.
    """
    gethostuuid = ctypes.CDLL(None, use_errno=True).gethostuuid
    gethostuuid.argtypes = (ctypes.POINTER(ctypes.c_ubyte), ctypes.POINTER(ctypes.c_long))
    gethostuuid.restype = ctypes.c_int
    identifier = (ctypes.c_ubyte * 16)()
    timeout = (ctypes.c_long * 2)(2, 0)
    if gethostuuid(identifier, timeout) != 0 or not any(identifier):
        raise OSError("Cannot determine the identity of this Mac for local-folder recovery.")
    return bytes(identifier).hex()


@cache
def recovery_owner() -> str:
    """Derive a stable per-computer token without storing raw system identifiers.

    Returns:
        str: Namespaced hash of the machine identifier.

    Raises:
        OSError: No stable host identity could be read on this computer.
    """
    if sys.platform == "win32":
        import winreg

        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as key:
            identifier, _ = winreg.QueryValueEx(key, "MachineGuid")
    elif sys.platform == "darwin":
        identifier = _macos_host_id()
    else:
        identifier = Path("/etc/machine-id").read_text(encoding="ascii")
    if not isinstance(identifier, str) or not identifier.strip():
        raise OSError("Cannot determine the computer identity for local-folder recovery.")
    return hashlib.sha256(f"pyliz-recovery/{sys.platform}/{identifier.strip().lower()}".encode()).hexdigest()
