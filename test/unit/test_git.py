"""Verify tool discovery without modifying real repositories."""

import subprocess
from types import SimpleNamespace

import pytest

from pylizlib.core.os.git import GitUnavailableError, resolve_git


def test_git_discovery_checks_fixed_command(monkeypatch, tmp_path):
    executable = tmp_path / "git"
    executable.write_text("test")
    executable.chmod(0o755)
    monkeypatch.setattr("pylizlib.core.os.git.shutil.which", lambda name: str(executable))
    calls = []
    monkeypatch.setattr(subprocess, "run", lambda args, **kwargs: calls.append((args, kwargs)) or SimpleNamespace(returncode=0, stdout="git version 2.45\n"))
    assert resolve_git() == executable
    assert calls[0][0] == [str(executable), "--version"]
    assert calls[0][1]["stdin"] == subprocess.DEVNULL
    assert calls[0][1]["timeout"] == 5


def test_configured_git_does_not_fall_back_to_path(monkeypatch, tmp_path):
    monkeypatch.setattr("pylizlib.core.os.git.shutil.which", lambda name: pytest.fail("fallback"))
    with pytest.raises(GitUnavailableError):
        resolve_git(str(tmp_path / "missing"))
    with pytest.raises(GitUnavailableError):
        resolve_git("relative/git")


def test_wrong_or_timed_out_executable_is_rejected(monkeypatch, tmp_path):
    executable = tmp_path / "git"
    executable.write_text("test")
    executable.chmod(0o755)
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="other"))
    with pytest.raises(GitUnavailableError):
        resolve_git(str(executable))

    def timeout(*args, **kwargs):
        raise subprocess.TimeoutExpired("git", 5)

    monkeypatch.setattr(subprocess, "run", timeout)
    with pytest.raises(GitUnavailableError):
        resolve_git(str(executable))


def test_common_locations_are_checked_when_path_is_missing(monkeypatch, tmp_path):
    executable = tmp_path / "git"
    executable.write_text("test")
    executable.chmod(0o755)
    monkeypatch.setattr("pylizlib.core.os.git.shutil.which", lambda name: None)
    monkeypatch.setattr("pylizlib.core.os.git._common_locations", lambda: (executable,))
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: SimpleNamespace(returncode=0, stdout="git version 2.45\n"))
    assert resolve_git() == executable


def test_non_utf8_git_output_is_rejected(monkeypatch, tmp_path):
    executable = tmp_path / "git"
    executable.write_text("test")
    executable.chmod(0o755)

    def bad_output(*args, **kwargs):
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid")

    monkeypatch.setattr(subprocess, "run", bad_output)
    with pytest.raises(GitUnavailableError):
        resolve_git(str(executable))
