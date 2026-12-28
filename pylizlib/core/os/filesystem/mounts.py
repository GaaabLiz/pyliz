"""Identify the mounted filesystem serving an existing native path."""

import os
import re
import subprocess
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class MountIdentity:
    """Filesystem type and source as reported by the host.

    Attributes:
        filesystem (str): Native filesystem type reported by the operating system.
        source (str): Device, server/share, or other source mounted at the path.
    """

    filesystem: str
    source: str


def _unescape_mount(value: str) -> str:
    """Decode octal escapes in a native mount-table field.

    Args:
        value (str): One escaped field from a mount listing.

    Returns:
        str: The field with octal escapes decoded.
    """
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _linux_entries(table: str) -> Iterator[tuple[Path, MountIdentity]]:
    """Parse mountpoints and sources from Linux mountinfo.

    Args:
        table (str): Text read from ``/proc/self/mountinfo``.

    Returns:
        Iterator[tuple[Path, MountIdentity]]: Parsed mountpoints and their filesystem identities.
    """
    for line in table.splitlines():
        fixed, separator, extra = line.partition(" - ")
        fields, filesystem = fixed.split(), extra.split()
        if separator and len(fields) >= 5 and len(filesystem) >= 2:
            yield Path(_unescape_mount(fields[4])), MountIdentity(filesystem[0], _unescape_mount(filesystem[1]))


def _macos_entries(table: str) -> Iterator[tuple[Path, MountIdentity]]:
    """Parse mountpoints and sources from Darwin's native mount listing.

    Args:
        table (str): Output of the system ``mount`` command.

    Returns:
        Iterator[tuple[Path, MountIdentity]]: Parsed mountpoints and their filesystem identities.
    """
    for line in table.splitlines():
        match = re.fullmatch(r"(.+) on (.+) \(([^,)]+)(?:,.*)?\)", line)
        if match:
            source, point, filesystem = match.groups()
            yield Path(_unescape_mount(point)), MountIdentity(filesystem, _unescape_mount(source))


def _windows_mount(path: Path) -> MountIdentity:
    """Resolve a UNC or mapped drive through Windows network APIs.

    Args:
        path (Path): Existing path whose drive or UNC share should be identified.

    Returns:
        MountIdentity: Resolved drive type and network source.

    Raises:
        OSError: A mapped network drive cannot be resolved.
    """
    import ctypes
    from ctypes import wintypes

    anchor = path.anchor
    drive_type = ctypes.WinDLL("kernel32", use_last_error=True).GetDriveTypeW
    drive_type.argtypes = (wintypes.LPCWSTR,)
    drive_type.restype = wintypes.UINT
    if drive_type(anchor) != 4:
        return MountIdentity("local", anchor)
    if path.drive.startswith("\\\\"):
        source = path.drive
    else:
        lookup = ctypes.WinDLL("mpr", use_last_error=True).WNetGetConnectionW
        lookup.argtypes = (wintypes.LPCWSTR, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
        lookup.restype = wintypes.DWORD
        capacity = wintypes.DWORD(32768)
        buffer = ctypes.create_unicode_buffer(capacity.value)
        error = lookup(path.drive, buffer, ctypes.byref(capacity))
        if error:
            raise OSError(error, "Could not resolve the mapped network drive.")
        source = buffer.value
    return MountIdentity("smb", source.replace("\\", "/"))


def get_mount_identity(path: Path) -> MountIdentity:
    """Return the filesystem type and source for an existing path.

    Args:
        path (Path): Existing path served by the mount to identify.

    Returns:
        MountIdentity: Filesystem type and native source covering ``path``.

    Raises:
        OSError: The path or mount identity cannot be determined.
    """
    path = Path(path).resolve(strict=True)
    if os.name == "nt":
        return _windows_mount(path)
    if sys.platform == "darwin":
        result = subprocess.run(["/sbin/mount"], check=True, capture_output=True, text=True, timeout=5)
        entries = _macos_entries(result.stdout)
    elif sys.platform.startswith("linux"):
        entries = _linux_entries(Path("/proc/self/mountinfo").read_text())
    else:
        raise OSError("Mount identification is unavailable for this operating system.")
    candidates = [(len(point.parts), identity) for point, identity in entries if path.is_relative_to(point)]
    if not candidates:
        raise OSError(f"Cannot identify the filesystem serving '{path}'.")
    return max(enumerate(candidates), key=lambda item: (item[1][0], item[0]))[1][1]


def network_share_key(filesystem: str, source: str) -> tuple[str, str]:
    """Normalize native SMB mount spelling while retaining the share path.

    Args:
        filesystem (str): Native filesystem label returned by the host.
        source (str): Device or server/share string reported by the mount table.

    Returns:
        tuple[str, str]: Normalized protocol and source used for identity comparison.
    """
    filesystem = filesystem.casefold()
    if filesystem in {"smb", "smbfs", "cifs"}:
        source = source.replace("\\", "/").rstrip("/")
        source = re.sub(r"^//[^/]*@", "//", source)
        return "smb", source.casefold()
    if filesystem in {"nfs", "nfs4"}:
        return "nfs", source.rstrip("/")
    return filesystem, source
