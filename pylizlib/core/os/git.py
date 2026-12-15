"""Locate and check the Git executable used by applications.

This module deals only with the external tool. Repository contents and user
choices belong to the application that calls it. A configured path is never
silently replaced by another executable found on PATH.
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path


class GitUnavailableError(RuntimeError):
    """Git is missing, cannot be executed, or did not identify itself as Git."""


def _common_locations():
    """Return conventional installation paths for the current platform."""
    if sys.platform == "win32":
        roots = (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"))
        return tuple(Path(root) / "Git" / "cmd" / "git.exe" for root in roots if root)
    if sys.platform == "darwin":
        return (Path("/opt/homebrew/bin/git"), Path("/usr/local/bin/git"), Path("/usr/bin/git"))
    return (Path("/usr/local/bin/git"), Path("/usr/bin/git"))


def _check_git(candidate: Path, timeout: float) -> bool:
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        return False
    try:
        result = subprocess.run(
            [str(candidate), "--version"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, UnicodeError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and result.stdout.startswith("git version ")


def resolve_git(configured: str = "", *, timeout: float = 5.0) -> Path:
    """Return verified Git, preferring a manual path, PATH, then common locations.

    A manually configured path must be absolute and never falls back to another
    executable. The fixed version probe uses no shell or repository contents.
    """
    value = configured.strip()
    if value:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            raise GitUnavailableError("The configured Git path must be absolute")
        if _check_git(candidate, timeout):
            return candidate
        raise GitUnavailableError("The configured Git executable is unavailable")
    found = shutil.which("git")
    candidates = ((Path(found),) if found else ()) + _common_locations()
    checked = set()
    for candidate in candidates:
        if candidate in checked:
            continue
        checked.add(candidate)
        if _check_git(candidate, timeout):
            return candidate
    raise GitUnavailableError("Git is unavailable on this computer")
