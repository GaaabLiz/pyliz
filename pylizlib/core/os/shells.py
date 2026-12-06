"""Discover installed command interpreters without executing them."""

import os
import platform
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath

from pylizlib.core.os.commands import is_software_installed


class Shell(StrEnum):
    """Command-line conventions for the supported interpreters."""

    POSIX = "sh"
    POWERSHELL = "powershell"
    CMD = "cmd"


# Retain the name used by the Qt runner and existing callers.
ShellFamily = Shell


@dataclass(frozen=True)
class ShellProfile:
    """A named interpreter configuration."""

    name: str
    executable: str
    family: Shell


@dataclass(frozen=True)
class DiscoveredShell:
    """An installed shell found in a standard location."""

    name: str
    executable: Path
    family: ShellFamily


def shell_path_key(path: str | os.PathLike[str]) -> str:
    """Return a lexical path key using the host's case and separator rules."""
    return os.path.normcase(os.path.normpath(path))


def _windows_candidates() -> list[tuple[str, PureWindowsPath, ShellFamily]]:
    windows = PureWindowsPath(os.environ.get("SystemRoot", r"C:\Windows"))
    programs = {
        PureWindowsPath(os.environ.get(key, default))
        for key, default in (
            ("ProgramFiles", r"C:\Program Files"),
            ("ProgramFiles(x86)", r"C:\Program Files (x86)"),
        )
    }
    candidates = [
        ("Command Prompt", windows / "System32/cmd.exe", ShellFamily.CMD),
        (
            "Windows PowerShell",
            windows / "System32/WindowsPowerShell/v1.0/powershell.exe",
            ShellFamily.POWERSHELL,
        ),
    ]
    for directory in sorted(programs):
        candidates.extend(
            (
                ("PowerShell", directory / "PowerShell/7/pwsh.exe", ShellFamily.POWERSHELL),
                ("Git Bash", directory / "Git/bin/bash.exe", ShellFamily.POSIX),
            )
        )
    return candidates


def _unix_candidates(system: str) -> list[tuple[str, PurePosixPath, ShellFamily]]:
    directories = [PurePosixPath("/bin"), PurePosixPath("/usr/bin"), PurePosixPath("/usr/local/bin")]
    if system == "Darwin":
        directories.append(PurePosixPath("/opt/homebrew/bin"))
    entries = (
        ("sh", "sh", ShellFamily.POSIX),
        ("Bash", "bash", ShellFamily.POSIX),
        ("Zsh", "zsh", ShellFamily.POSIX),
        ("Fish", "fish", ShellFamily.POSIX),
        ("Dash", "dash", ShellFamily.POSIX),
        ("KornShell", "ksh", ShellFamily.POSIX),
        ("PowerShell", "pwsh", ShellFamily.POWERSHELL),
    )
    return [(name, directory / executable, family) for directory in directories for name, executable, family in entries]


def discover_shells() -> list[DiscoveredShell]:
    """Return accessible interpreters from known Windows, macOS and Linux paths."""
    system = platform.system()
    if system == "Windows":
        candidates = [(name, Path(str(path)), family) for name, path, family in _windows_candidates()]
    elif system in {"Darwin", "Linux"}:
        candidates = _unix_candidates(system)
    else:
        return []

    discovered = {}
    for name, path, family in candidates:
        executable = Path(str(path))
        key = shell_path_key(executable)
        if key in discovered or not executable.is_absolute():
            continue
        try:
            available = is_software_installed(executable)
        except OSError:
            continue
        if available:
            discovered[key] = DiscoveredShell(name, executable, family)
    return list(discovered.values())
