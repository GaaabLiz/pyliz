"""Operating-system queries and user-facing system integrations."""

import ctypes
import getpass
import os
import platform
import subprocess
import sys
from pathlib import Path


def open_system_folder(path):
    """
    Open a system folder (or file) in the default file explorer/application.
    :param path: path to the folder or file
    :return:
    """
    if not os.path.exists(path):
        raise FileNotFoundError(f"Path {path} does not exist!")

    if sys.platform == "win32":
        if hasattr(os, "startfile"):
            os.startfile(path)
        else:
            subprocess.Popen(["explorer", path])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", path])
    else:
        subprocess.Popen(["xdg-open", path])


def is_os_unix() -> bool:
    """
    Check if the operating system is Unix-based (Linux, MacOS)
    :return: True if the operating system is Unix-based, False otherwise
    """
    current_os = platform.system()
    return current_os in ["Linux", "Darwin"]


def is_os_windows() -> bool:
    """
    Check if the operating system is Windows
    :return: True if the operating system is Windows, False otherwise
    """
    current_os = platform.system()
    return current_os == "Windows"


def get_system_username() -> str:
    """
    Get the current system username
    :return: The current system username
    """
    return getpass.getuser()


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
        raise OSError("Cannot determine the identity of this Mac.")
    return bytes(identifier).hex()


def machine_identifier() -> str:
    """Read the native machine identifier for local use. Do not log this value.

    Returns:
        str: Native identifier without surrounding whitespace.

    Raises:
        OSError: If the machine identifier is missing or unreadable.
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
        raise OSError("Cannot determine the computer identity.")
    return identifier.strip()
