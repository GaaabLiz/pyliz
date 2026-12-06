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
