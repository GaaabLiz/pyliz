"""Locate and check the Git executable used by applications.

This module deals only with the external tool. Repository contents and user
choices belong to the application that calls it. A configured path is never
silently replaced by another executable found on PATH.
"""

import os
import shutil
import subprocess
from pathlib import Path


class GitUnavailableError(RuntimeError):
    """Git is missing, cannot be executed, or did not identify itself as Git."""


def resolve_git(configured: str = "", *, timeout: float = 5.0) -> Path:
    """Return a verified Git executable, using PATH only when no path is set.

    ``configured`` must be an absolute executable path when provided. The
    version probe uses fixed arguments and a timeout; it does not inspect a
    repository or invoke a shell.
    """
    value = configured.strip()
    if value:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            raise GitUnavailableError("The configured Git path must be absolute")
    else:
        found = shutil.which("git")
        if found is None:
            raise GitUnavailableError("Git was not found on PATH")
        candidate = Path(found)
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise GitUnavailableError("The Git executable is unavailable or not executable")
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
    except (OSError, subprocess.SubprocessError) as error:
        raise GitUnavailableError("The Git executable could not be checked") from error
    if result.returncode != 0 or not result.stdout.startswith("git version "):
        raise GitUnavailableError("The selected executable did not identify itself as Git")
    return candidate
