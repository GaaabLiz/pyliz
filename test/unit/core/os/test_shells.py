from pathlib import PurePosixPath

import pytest

from pylizlib.core.os import shells
from pylizlib.core.os.shells import DiscoveredShell, ShellFamily, ShellProfile


def test_shell_profile_keeps_its_name_executable_and_family():
    profile = ShellProfile("Bash", "/usr/bin/bash", ShellFamily.POSIX)
    assert (profile.name, profile.executable, profile.family) == (
        "Bash",
        "/usr/bin/bash",
        ShellFamily.POSIX,
    )


@pytest.mark.parametrize(("system", "homebrew"), [("Linux", False), ("Darwin", True)])
def test_unix_candidates_include_standard_paths(system, homebrew):
    candidates = {(path, family) for _, path, family in shells._unix_candidates(system)}
    assert (PurePosixPath("/usr/bin/bash"), ShellFamily.POSIX) in candidates
    assert ((PurePosixPath("/opt/homebrew/bin/bash"), ShellFamily.POSIX) in candidates) is homebrew


def test_windows_candidates_use_known_installation_roots(monkeypatch):
    monkeypatch.setenv("SystemRoot", r"D:\Windows")
    monkeypatch.setenv("ProgramFiles", r"E:\Apps")
    monkeypatch.setenv("ProgramFiles(x86)", r"E:\Apps")
    candidates = {(str(path), family) for _, path, family in shells._windows_candidates()}
    assert (r"D:\Windows\System32\cmd.exe", ShellFamily.CMD) in candidates
    assert (r"E:\Apps\PowerShell\7\pwsh.exe", ShellFamily.POWERSHELL) in candidates
    assert len(candidates) == 4


def test_discovery_skips_missing_inaccessible_and_duplicate_executables(monkeypatch, tmp_path):
    missing = tmp_path / "missing"
    blocked = tmp_path / "blocked"
    executable = tmp_path / "bash"
    alias = tmp_path / "bin" / ".." / "bash"
    family = ShellFamily.POSIX
    monkeypatch.setattr(shells.platform, "system", lambda: "Linux")
    monkeypatch.setattr(
        shells,
        "_unix_candidates",
        lambda _: [
            ("Missing", missing, family),
            ("Blocked", blocked, family),
            ("Bash", executable, family),
            ("Duplicate", alias, family),
        ],
    )
    checked = []

    def check(path):
        checked.append(path)
        if path == blocked:
            raise PermissionError
        return path == executable

    monkeypatch.setattr(shells, "is_software_installed", check)
    assert shells.discover_shells() == [DiscoveredShell("Bash", executable, family)]
    assert checked == [missing, blocked, executable]
    assert shells.shell_path_key(alias) == shells.shell_path_key(executable)


def test_unknown_platform_has_no_shell_candidates(monkeypatch):
    monkeypatch.setattr(shells.platform, "system", lambda: "Other")
    assert shells.discover_shells() == []
