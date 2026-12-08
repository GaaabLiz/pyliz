"""Run shell commands with Qt event handling and independent output streams."""

import os
import signal
import subprocess
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from enum import StrEnum
from functools import partial
from math import isfinite
from pathlib import Path, PureWindowsPath
from time import monotonic
from typing import TYPE_CHECKING

from PySide6.QtCore import QCoreApplication, QEventLoop, QProcess, QProcessEnvironment, QTimer

from pylizlib.core.data.text.stream import StreamTextDecoder
from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.shells import ShellFamily

if TYPE_CHECKING:
    from pylizlib.qt.terminal import TerminalSession

type TerminalStarted = Callable[["TerminalSession"], None]
type StreamSink = Callable[[str, bytes], None]
type StopRequested = Callable[[], bool]


@dataclass(frozen=True)
class ShellCommand:
    """A shell invocation with an explicit working directory and optional environment."""

    executable: str
    family: ShellFamily
    text: str
    directory: Path
    timeout_seconds: float = 60
    output_encoding: str = ""
    environment: Mapping[str, str] | None = None
    load_profile: bool = False
    interactive: bool = False


@dataclass(frozen=True)
class CommandResult:
    """Exit status of a successfully completed command."""

    exit_code: int


class CommandError(RuntimeError):
    """The command could not start, complete, or stop cleanly."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class CommandCancelled(CommandError):
    """Cancellation was requested by the caller."""


class CommandTimeout(CommandError):
    """The command exceeded its execution deadline."""


class CommandState(StrEnum):
    """Status of a command in an ordered sequence."""

    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    TIMEOUT = "timeout"
    CANCELLED = "cancelled"


class ShellRunner:
    """Run commands synchronously with a configurable graceful-cancellation interval."""

    def __init__(self, *, cancellation_grace_period_seconds: float = 0.5):
        """Set how long POSIX commands may handle SIGTERM before they are forced down.

        Args:
            cancellation_grace_period_seconds (float): Seconds to wait after SIGTERM before forcing termination.
                Zero forces termination immediately. The default preserves the historical half-second wait.

        Raises:
            TypeError: The interval is not a number.
            ValueError: The interval is negative, infinite or NaN.
        """
        self.cancellation_grace_period_seconds = cancellation_grace_period_seconds

    @property
    def cancellation_grace_period_seconds(self) -> float:
        """The active POSIX SIGTERM grace interval in seconds."""
        return self._cancellation_grace_period_seconds

    @cancellation_grace_period_seconds.setter
    def cancellation_grace_period_seconds(self, seconds: float) -> None:
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)):
            raise TypeError("cancellation_grace_period_seconds must be a number.")
        try:
            value = float(seconds)
        except OverflowError as error:
            raise ValueError("cancellation_grace_period_seconds must be finite and non-negative.") from error
        if not isfinite(value) or value < 0:
            raise ValueError("cancellation_grace_period_seconds must be finite and non-negative.")
        self._cancellation_grace_period_seconds = value

    def run(
        self,
        command: ShellCommand,
        output: Callable[[str], None] | None = None,
        *,
        stream_output: StreamSink | None = None,
        is_cancelled: StopRequested | None = None,
        on_terminal: TerminalStarted | None = None,
    ) -> CommandResult:
        """Stream output and return the exit code, or raise a command error."""
        if QCoreApplication.instance() is None:
            raise RuntimeError("The Qt application must be initialized before running a command.")
        if is_cancelled is not None and is_cancelled():
            raise CommandCancelled("Script cancelled.")
        if command.interactive:
            from pylizlib.qt.terminal import run_terminal

            if on_terminal is None:
                raise CommandError("Interactive commands require a terminal window.")
            return run_terminal(command, on_terminal, stream_output, output, is_cancelled)
        return _CommandExecution(
            command,
            output,
            stream_output,
            is_cancelled,
            self.cancellation_grace_period_seconds,
        ).execute()

    def run_sequence(
        self,
        commands: Sequence[ShellCommand],
        output: Callable[[str], None] | None = None,
        *,
        on_state: Callable[[int, CommandState], None] | None = None,
        open_stream: Callable[[int], AbstractContextManager[StreamSink]] | None = None,
        is_cancelled: StopRequested | None = None,
        continue_on_error: bool = False,
        on_terminal: TerminalStarted | None = None,
    ) -> tuple[CommandResult, ...]:
        """Continue after failures when enabled; failed commands are omitted from results."""
        results = []
        for index, command in enumerate(commands):
            if is_cancelled is not None and is_cancelled():
                raise CommandCancelled("Script cancelled.")
            with open_stream(index) if open_stream is not None else nullcontext() as sink:
                if on_state is not None:
                    on_state(index, CommandState.RUNNING)
                try:
                    options = {"on_terminal": on_terminal} if command.interactive else {}
                    result = self.run(command, output, stream_output=sink, is_cancelled=is_cancelled, **options)
                except Exception as error:
                    if on_state is not None:
                        on_state(index, _failure_state(error))
                    if not continue_on_error or isinstance(error, CommandCancelled):
                        raise
                    logger.warning(
                        "Command {} failed; continuing sequence ({})",
                        index + 1,
                        type(error).__name__,
                    )
                    continue
                if on_state is not None:
                    on_state(index, CommandState.COMPLETED)
                results.append(result)
        return tuple(results)


def _failure_state(error: Exception) -> CommandState:
    if isinstance(error, CommandCancelled):
        return CommandState.CANCELLED
    if isinstance(error, CommandTimeout):
        return CommandState.TIMEOUT
    return CommandState.FAILED


def supports_shell_profile(executable: str, family: ShellFamily) -> bool:
    """Return whether the interpreter has a supported startup profile convention."""
    if family is ShellFamily.POWERSHELL:
        return True
    name = PureWindowsPath(executable).stem.casefold() if os.name == "nt" else Path(executable).name
    return family is ShellFamily.POSIX and name in {"bash", "zsh", "sh", "dash", "ksh", "fish"}


def _shell_arguments(command: ShellCommand) -> list[str]:
    if command.load_profile and not supports_shell_profile(command.executable, command.family):
        raise CommandError("The selected shell does not support loading a startup profile.")
    if command.family is ShellFamily.CMD:
        if os.name != "nt":
            raise CommandError("Command Prompt is available on Windows only.")
        return ["/D", "/S", "/C", command.text]
    if command.family is ShellFamily.POWERSHELL:
        profile = [] if command.load_profile else ["-NoProfile"]
        mode = [] if command.interactive else ["-NonInteractive"]
        return ["-NoLogo", *profile, *mode, "-Command", command.text]
    profile = ["-l"] if command.load_profile else []
    return [*profile, "-c", command.text]


def _configure_process(process: QProcess, command: ShellCommand) -> list[str]:
    arguments = _shell_arguments(command)
    process.setProcessChannelMode(QProcess.ProcessChannelMode.SeparateChannels)
    if os.name == "posix":
        process.setUnixProcessParameters(QProcess.UnixProcessFlag.CreateNewSession)
    process.setWorkingDirectory(str(command.directory))
    if command.environment is not None:
        environment = QProcessEnvironment()
        for name, value in command.environment.items():
            environment.insert(name, value)
        process.setProcessEnvironment(environment)
    if command.family is ShellFamily.CMD:
        process.setNativeArguments(f'/D /S /C "{command.text}"')
        return []
    return arguments


class _CommandExecution:
    """Own Qt signals and process state for one invocation."""

    def __init__(
        self,
        command: ShellCommand,
        output: Callable[[str], None] | None,
        stream_output: StreamSink | None,
        is_cancelled: StopRequested | None,
        cancellation_grace_period_seconds: float,
    ):
        self.command = command
        self.output = output
        self.stream_output = stream_output
        self.is_cancelled = is_cancelled
        self.cancellation_grace_period_seconds = cancellation_grace_period_seconds
        self.process = QProcess()
        self.arguments = _configure_process(self.process, command)
        self.loop = QEventLoop()
        self.timer = QTimer()
        self.timer.setInterval(40)
        self.pid = 0
        self.deadline = 0.0
        self.failure: Exception | None = None
        self.force_stop_at: float | None = None
        self.drains = self._connect_drains()
        self.process.started.connect(self._started)
        self.process.errorOccurred.connect(self._process_error)
        self.process.finished.connect(self._finished)
        self.timer.timeout.connect(self._check_deadline)

    def _connect_drains(self):
        channels = (
            (self.process.readyReadStandardOutput, "stdout", self.process.readAllStandardOutput),
            (self.process.readyReadStandardError, "stderr", self.process.readAllStandardError),
        )
        drains = []
        for ready, name, read in channels:
            decoder = StreamTextDecoder(self.command.output_encoding)
            handler = partial(self._drain, name, read, decoder)
            ready.connect(handler)
            drains.append((ready, handler))
        return drains

    def execute(self) -> CommandResult:
        self.deadline = monotonic() + min(5, self.command.timeout_seconds)
        try:
            self.timer.start()
            self.process.start(self.command.executable, self.arguments)
            if self.process.state() != QProcess.ProcessState.NotRunning:
                self.loop.exec()
            for _, drain in self.drains:
                drain(final=True)
        finally:
            self.timer.stop()
            self.timer.timeout.disconnect(self._check_deadline)
            for ready, drain in self.drains:
                ready.disconnect(drain)
            self.process.started.disconnect(self._started)
            self.process.errorOccurred.disconnect(self._process_error)
            self.process.finished.disconnect(self._finished)
            if self.process.state() != QProcess.ProcessState.NotRunning:
                self._force_stop()
                self.process.waitForFinished(5000)
        if self.failure is not None:
            raise self.failure
        code = self.process.exitCode()
        logger.debug("Shell process exited pid=%s exit_code=%s", self.pid, code)
        if self.process.exitStatus() != QProcess.ExitStatus.NormalExit or code != 0:
            raise CommandError("The shell command failed.", code)
        return CommandResult(code)

    def _drain(self, name, read, decoder, *, final=False):
        try:
            raw = bytes(read().data())
            if raw and self.stream_output is not None:
                self.stream_output(name, raw)
            if self.output is not None and (text := decoder.decode(raw, final=final)):
                self.output(text)
        except Exception as error:
            self.failure = error
            self._force_stop()

    def _started(self):
        self.pid = self.process.processId()
        self.deadline = monotonic() + self.command.timeout_seconds
        logger.debug("Shell process started family=%s pid=%s", self.command.family, self.pid)
        self.process.closeWriteChannel()

    def _process_error(self, error):
        if error == QProcess.ProcessError.FailedToStart:
            self.failure = self.failure or CommandError("Could not start the configured shell.")
            self.loop.quit()

    def _finished(self):
        if self.force_stop_at is not None:
            self._force_stop()
        self.loop.quit()

    def _check_deadline(self):
        now = monotonic()
        if self.force_stop_at is not None:
            if now >= self.force_stop_at:
                self._force_stop()
            return
        if self.failure is not None:
            return
        if self.is_cancelled is not None and self.is_cancelled():
            self._cancel(now)
        elif now >= self.deadline:
            self.failure = CommandTimeout("The command exceeded its timeout.") if self.pid else CommandError("Could not start the configured shell.")
            self._force_stop()

    def _cancel(self, now: float):
        self.failure = CommandCancelled("Script cancelled.")
        if os.name == "posix" and self.pid:
            try:
                _signal_group(self.pid, signal.SIGTERM)
            except OSError:
                pass
            else:
                if self.cancellation_grace_period_seconds == 0:
                    self._force_stop()
                else:
                    self.force_stop_at = now + self.cancellation_grace_period_seconds
                return
        self._force_stop()

    def _force_stop(self):
        self.force_stop_at = None
        logger.debug("Stopping shell process pid=%s", self.pid)
        try:
            _stop_tree(self.pid)
        except Exception as error:
            self.failure = error
        finally:
            if self.process.state() != QProcess.ProcessState.NotRunning:
                self.process.kill()


def _stop_tree(pid: int):
    if pid <= 0:
        return
    if os.name == "posix":
        _signal_group(pid, signal.SIGKILL)
    elif os.name == "nt":
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        result = subprocess.run(
            [str(system_root / "System32/taskkill.exe"), "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
            timeout=5,
            check=False,
        )
        if result.returncode:
            raise CommandError("The command process tree could not be stopped.")


def _signal_group(pid: int, sig: int):
    try:
        os.killpg(pid, sig)
    except ProcessLookupError:
        pass
