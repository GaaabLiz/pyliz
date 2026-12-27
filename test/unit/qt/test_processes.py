"""Cross-platform contracts for the Qt command runner."""

import os
import sys
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest
from PySide6.QtWidgets import QApplication

from pylizlib.core.os.shells import ShellFamily
from pylizlib.qt.processes import (
    CommandCancelled,
    CommandError,
    CommandState,
    CommandTimeout,
    ShellCommand,
    ShellRunner,
)


@pytest.fixture(scope="module", autouse=True)
def application():
    return QApplication.instance() or QApplication([])


def command(directory, code, **kwargs):
    # Python's -c option gives the same controlled test process on all three platforms.
    return ShellCommand(sys.executable, ShellFamily.POSIX, code, directory, **kwargs)


def test_run_streams_raw_and_decoded_output_with_cwd_and_environment(tmp_path):
    raw = {"stdout": bytearray(), "stderr": bytearray()}
    decoded = []
    code = (
        "import os, sys; "
        "sys.stdout.buffer.write(os.environ['PYLIZ_TEST'].encode()); "
        "assert os.path.samefile(os.getcwd(), os.environ['PYLIZ_CWD']); "
        "assert sys.stdin.read() == ''; "
        "sys.stderr.buffer.write(b'warning')"
    )
    spec = command(tmp_path, code, environment={**os.environ, "PYLIZ_TEST": "caffè", "PYLIZ_CWD": str(tmp_path)})
    result = ShellRunner().run(spec, decoded.append, stream_output=lambda name, data: raw[name].extend(data))
    assert result.exit_code == 0
    assert raw == {"stdout": "caffè".encode(), "stderr": b"warning"}
    assert "caffè" in "".join(decoded) and "warning" in "".join(decoded)


def test_sequence_stops_on_failure_and_closes_each_opened_stream(tmp_path):
    states = []
    opened = []
    closed = []

    @contextmanager
    def open_stream(index):
        opened.append(index)
        try:
            yield lambda *_: None
        finally:
            closed.append(index)

    specs = [command(tmp_path, code) for code in ("pass", "raise SystemExit(7)", "pass")]
    with pytest.raises(CommandError) as failed:
        ShellRunner().run_sequence(specs, on_state=lambda index, state: states.append((index, state)), open_stream=open_stream)
    assert failed.value.code == 7
    assert opened == closed == [0, 1]
    assert states == [
        (0, CommandState.RUNNING),
        (0, CommandState.COMPLETED),
        (1, CommandState.RUNNING),
        (1, CommandState.FAILED),
    ]


def test_failed_start_reports_command_error(tmp_path):
    spec = replace(command(tmp_path, "pass"), executable=str(tmp_path / "missing"))
    with pytest.raises(CommandError, match="Could not start"):
        ShellRunner().run(spec)


def test_timeout_stops_sequence(tmp_path):
    spec = command(tmp_path, "import time; time.sleep(20)", timeout_seconds=0.25)
    states = []
    with pytest.raises(CommandTimeout):
        ShellRunner().run_sequence([spec, spec], on_state=lambda _, state: states.append(state))
    assert states == [CommandState.RUNNING, CommandState.TIMEOUT]


def test_cancellation_after_receiving_output_stops_sequence(tmp_path):
    cancelled = Event()
    states = []
    spec = command(tmp_path, "import time; print('ready', flush=True); time.sleep(20)")
    with pytest.raises(CommandCancelled):
        ShellRunner().run_sequence(
            [spec, spec],
            on_state=lambda _, state: states.append(state),
            is_cancelled=cancelled.is_set,
            output=lambda _: cancelled.set(),
        )
    assert states == [CommandState.RUNNING, CommandState.CANCELLED]


@pytest.mark.skipif(os.name != "nt", reason="cmd.exe is specific to Windows")
def test_windows_native_command_keeps_quoted_arguments(tmp_path):
    shell = Path(os.environ["SystemRoot"]) / "System32/cmd.exe"
    spec = ShellCommand(str(shell), ShellFamily.CMD, 'echo "two words"', tmp_path)
    output = []
    assert ShellRunner().run(spec, output.append).exit_code == 0
    assert "".join(output).strip() == '"two words"'


def test_profile_flags_are_opt_in(tmp_path):
    from PySide6.QtCore import QProcess

    from pylizlib.qt.processes import _configure_process

    bash = ShellCommand("bash", ShellFamily.POSIX, "echo hello", tmp_path, load_profile=True)
    assert _configure_process(QProcess(), bash) == ["-l", "-c", "echo hello"]
    powershell = ShellCommand("pwsh", ShellFamily.POWERSHELL, "Write-Output hello", tmp_path, load_profile=True)
    assert _configure_process(QProcess(), powershell) == [
        "-NoLogo",
        "-NonInteractive",
        "-Command",
        "Write-Output hello",
    ]
    ordinary = ShellCommand("pwsh", ShellFamily.POWERSHELL, "exit", tmp_path)
    assert "-NoProfile" in _configure_process(QProcess(), ordinary)
    unsupported = ShellCommand("cmd.exe", ShellFamily.CMD, "exit", tmp_path, load_profile=True)
    with pytest.raises(CommandError, match="startup profile"):
        _configure_process(QProcess(), unsupported)


def test_interactive_terminal_reads_input_and_records_output(tmp_path):
    import os
    import shutil

    if os.name == "nt":
        executable = shutil.which("powershell.exe")
        family = ShellFamily.POWERSHELL
        text = '$answer = Read-Host "Prompt"; Write-Output "answer=$answer"'
    else:
        executable = shutil.which("sh")
        family = ShellFamily.POSIX
        text = 'test -t 0 && read -r answer && printf "answer=%s\\n" "$answer"'
    if executable is None:
        pytest.skip("The platform shell is unavailable.")
    command = ShellCommand(executable, family, text, tmp_path, interactive=True)
    captured = []
    result = ShellRunner().run(command, captured.append, on_terminal=lambda terminal: terminal.send("test-value\r"))
    assert result.exit_code == 0
    assert "answer=test-value" in "".join(captured)


def test_interactive_terminal_cancellation(tmp_path):
    import os
    import shutil

    if os.name == "nt":
        executable = shutil.which("cmd.exe")
        family = ShellFamily.CMD
        text = "set /p answer="
    else:
        executable = shutil.which("sh")
        family = ShellFamily.POSIX
        text = "read answer"
    if executable is None:
        pytest.skip("The platform shell is unavailable.")
    command = ShellCommand(executable, family, text, tmp_path, interactive=True)
    with pytest.raises(CommandCancelled):
        ShellRunner().run(command, on_terminal=lambda terminal: terminal.stop())


def test_interactive_terminal_password_is_not_echoed(tmp_path):
    import os
    from shlex import quote

    if os.name == "nt":
        pytest.skip("This test exercises POSIX controlling-terminal password prompts.")
    executable = str(Path("/bin/sh"))
    secret = "local-test-password"
    prompt = "Password: "
    python = quote(sys.executable)
    code = quote(f"import getpass; assert getpass.getpass({prompt!r}) == {secret!r}; print('accepted')")
    command = ShellCommand(executable, ShellFamily.POSIX, f"{python} -c {code}", tmp_path, interactive=True)
    captured = []
    sessions = []
    sent = False

    def receive(text):
        nonlocal sent
        captured.append(text)
        if not sent and prompt in "".join(captured):
            sent = True
            sessions[0].send(secret + "\r")

    assert ShellRunner().run(command, receive, on_terminal=sessions.append).exit_code == 0
    assert "accepted" in "".join(captured)
    assert secret not in "".join(captured)


@pytest.mark.parametrize("name", ["Command Prompt", "Git Bash", "Windows PowerShell", "Zsh", "Bash"])
def test_discovered_interpreters_support_background_and_terminal(tmp_path, name):
    from pylizlib.core.os.shells import discover_shells

    profile = next((shell for shell in discover_shells() if shell.name == name), None)
    if profile is None:
        pytest.skip(f"{name} is unavailable on this machine.")
    text = "echo pyliz-interactive-check"
    for interactive in (False, True):
        captured = []
        command = ShellCommand(
            str(profile.executable),
            profile.family,
            text,
            tmp_path,
            timeout_seconds=10,
            interactive=interactive,
        )
        result = ShellRunner().run(command, captured.append, on_terminal=lambda _: None)
        assert result.exit_code == 0
        assert "pyliz-interactive-check" in "".join(captured)


def test_conpty_adapter_uses_keyword_only_read_and_preserves_cmd_text(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from pylizlib.qt.terminal import _WindowsTerminal

    class Pty:
        pid = 123

        def __init__(self, _columns, _rows):
            self.arguments = ""

        def spawn(self, _executable, *, cwd, env, cmdline):
            self.arguments = cmdline
            return True

        def iseof(self):
            return False

        def read(self, *, blocking):
            assert not blocking
            return "hello"

    monkeypatch.setitem(sys.modules, "winpty", SimpleNamespace(PTY=Pty, WinptyError=RuntimeError))
    spec = ShellCommand("cmd.exe", ShellFamily.CMD, 'echo "two words"', tmp_path)
    terminal = _WindowsTerminal(spec, ["cmd.exe"], {})
    assert terminal.read(4096) == "hello"
    assert terminal.pty.arguments == ' /D /S /C "echo "two words""'


def test_conpty_cleanup_handles_process_exit_during_cancellation():
    from unittest.mock import Mock

    from pylizlib.qt.terminal import _WindowsTerminal

    terminal = _WindowsTerminal.__new__(_WindowsTerminal)
    terminal.pty = Mock()
    terminal._native_error = RuntimeError
    terminal.pty.iseof.return_value = True
    terminal.close()
    terminal.pty.cancel_io.assert_not_called()

    terminal.pty.iseof.return_value = False
    terminal.pty.cancel_io.side_effect = RuntimeError("Element not found.")
    terminal.pty.isalive.return_value = False
    terminal.close()
    terminal.pty.cancel_io.assert_called_once()

    terminal.pty.isalive.return_value = True
    with pytest.raises(RuntimeError, match="Element not found"):
        terminal.close()
