"""Run a command in an attached POSIX PTY or Windows pseudoconsole."""

import errno
import os
import struct
import subprocess
from collections.abc import Callable, Iterator
from pathlib import Path
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import monotonic, sleep

from pylizlib.core.data.text.stream import StreamTextDecoder
from pylizlib.core.os.shells import ShellFamily
from pylizlib.qt.processes import (
    CommandCancelled,
    CommandError,
    CommandResult,
    CommandTimeout,
    ShellCommand,
    StopRequested,
    StreamSink,
    _shell_arguments,
    _stop_tree,
)


class TerminalSession:
    """Exchange input and output with an interactive terminal on another thread."""

    def __init__(self):
        self.input: Queue[str] = Queue(maxsize=256)
        self.output: Queue[bytes] = Queue(maxsize=128)
        self.cancelled = Event()
        self.finished = Event()

    def send(self, data: str):
        """Queue keyboard input for the running terminal."""
        if not self.finished.is_set():
            try:
                self.input.put_nowait(data)
            except Full:
                pass

    def drain_output(self) -> Iterator[bytes]:
        """Yield buffered output without blocking the GUI thread."""
        for _ in range(self.output.maxsize):
            try:
                yield self.output.get_nowait()
            except Empty:
                return

    def stop(self):
        """Request cancellation of the command."""
        self.cancelled.set()


class _PosixTerminal:
    """Attach the child shell to a PTY without running Python after fork."""

    def __init__(self, argv: list[str], directory: Path, environment: dict[str, str]):
        import fcntl
        import termios

        self.master, slave = os.openpty()
        try:
            fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 24, 80, 0, 0))
            # Opening the slave inside the new session makes it the controlling terminal.
            launcher = 'exec 0<"$1" 1>"$1" 2>&1 || exit 126; shift; exec "$@"'
            self.process = subprocess.Popen(
                ["/bin/sh", "-c", launcher, "pyliz-terminal", os.ttyname(slave), *argv],
                stdin=slave,
                stdout=slave,
                stderr=slave,
                cwd=directory,
                env=environment,
                start_new_session=True,
            )
        except BaseException:
            os.close(self.master)
            raise
        finally:
            os.close(slave)

    @property
    def exitstatus(self) -> int | None:
        return self.process.poll()

    @property
    def pid(self) -> int:
        return self.process.pid

    def isalive(self) -> bool:
        return self.exitstatus is None

    def read(self, size: int) -> bytes:
        try:
            return os.read(self.master, size)
        except OSError as error:
            if error.errno == errno.EIO:
                raise EOFError from error
            raise

    def write(self, data: bytes):
        os.write(self.master, data)

    def close(self):
        os.close(self.master)
        self.process.wait(timeout=5)


class _WindowsTerminal:
    """Connect to ConPTY with the native command line expected by CMD."""

    def __init__(self, command: ShellCommand, argv: list[str], environment: dict[str, str]):
        from winpty import PTY, WinptyError

        self._native_error = WinptyError
        self.pty = PTY(80, 24)
        arguments = f' /D /S /C "{command.text}"' if command.family is ShellFamily.CMD else " " + subprocess.list2cmdline(argv[1:])
        environment_block = "\0".join(f"{key}={value}" for key, value in environment.items())
        if not self.pty.spawn(command.executable, cwd=str(command.directory), env=environment_block + "\0", cmdline=arguments):
            raise CommandError("Could not start the configured interactive shell.")

    @property
    def exitstatus(self) -> int | None:
        return self.pty.get_exitstatus()

    @property
    def pid(self) -> int:
        return self.pty.pid

    def isalive(self) -> bool:
        return self.pty.isalive()

    def read(self, _size: int) -> str:
        while not self.pty.iseof():
            if data := self.pty.read(blocking=False):
                return data
            if not self.pty.isalive():
                return self.pty.read(blocking=False)
            sleep(0.01)
        return ""

    def write(self, data: str):
        self.pty.write(data)

    def close(self):
        # ConPTY can finish the last read concurrently with cancellation.
        if self.pty.iseof():
            return
        try:
            self.pty.cancel_io()
        except self._native_error:
            if self.pty.isalive():
                raise


def _spawn(command: ShellCommand):
    argv = [command.executable, *_shell_arguments(command)]
    environment = dict(os.environ if command.environment is None else command.environment)
    environment["TERM"] = "xterm"
    environment.setdefault("COLUMNS", "80")
    environment.setdefault("LINES", "24")
    if os.name == "nt":
        return _WindowsTerminal(command, argv, environment)
    return _PosixTerminal(argv, command.directory, environment)


def _read_terminal(process, receive: Callable[[bytes | Exception | None], None]):
    try:
        while chunk := process.read(4096):
            receive(chunk.encode("utf-8") if isinstance(chunk, str) else chunk)
    except EOFError:
        pass
    except Exception as error:
        receive(error)
    finally:
        receive(None)


def _copy_input(session: TerminalSession, process):
    for _ in range(32):
        try:
            data = session.input.get_nowait()
        except Empty:
            return
        try:
            process.write(data if os.name == "nt" else data.encode("utf-8"))
        except (EOFError, OSError):
            if process.isalive():
                raise
            return


def run_terminal(
    command: ShellCommand,
    on_terminal: Callable[[TerminalSession], None],
    stream: StreamSink | None,
    output: Callable[[str], None] | None,
    is_cancelled: StopRequested | None,
) -> CommandResult:
    """Run the interactive process and capture its combined terminal output."""
    try:
        process = _spawn(command)
    except (OSError, ImportError) as error:
        raise CommandError("Could not start the configured interactive shell.") from error
    session = TerminalSession()
    chunks: Queue[bytes | Exception | None] = Queue(maxsize=128)

    def receive(chunk):
        while not session.finished.is_set():
            try:
                chunks.put(chunk, timeout=0.05)
                return
            except Full:
                continue

    reader = Thread(target=_read_terminal, args=(process, receive), daemon=True)
    reader.start()
    deadline = monotonic() + command.timeout_seconds
    decoder = StreamTextDecoder("utf-8" if os.name == "nt" else command.output_encoding)
    eof = False
    completed = False
    try:
        on_terminal(session)
        while True:
            if session.cancelled.is_set() or (is_cancelled and is_cancelled()):
                raise CommandCancelled("Script cancelled.")
            if monotonic() >= deadline:
                raise CommandTimeout("The command exceeded its timeout.")
            if eof and not process.isalive():
                break
            _copy_input(session, process)
            try:
                chunk = chunks.get(timeout=0.025)
            except Empty:
                continue
            if chunk is None:
                eof = True
                continue
            if isinstance(chunk, Exception):
                raise CommandError("Could not read the interactive terminal.") from chunk
            if stream is not None:
                stream("stdout", chunk)
            if output is not None and (text := decoder.decode(chunk)):
                output(text)
            try:
                session.output.put_nowait(chunk)
            except Full:
                try:
                    session.output.get_nowait()
                except Empty:
                    pass
                session.output.put_nowait(chunk)
        if output is not None and (tail := decoder.decode(b"", final=True)):
            output(tail)
        code = process.exitstatus
        completed = True
        if code != 0:
            raise CommandError("The shell command failed.", code)
        return CommandResult(code)
    finally:
        session.finished.set()
        try:
            if not completed and (os.name == "posix" or process.isalive()):
                _stop_tree(process.pid)
        finally:
            process.close()
            reader.join(timeout=1)
