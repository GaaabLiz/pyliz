"""Private, byte-preserving logs for runs made up of one or more commands."""

import os
import stat
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from shutil import copyfileobj, rmtree
from tempfile import NamedTemporaryFile, mkdtemp
from typing import BinaryIO
from zipfile import ZIP_DEFLATED, ZipFile

from pylizlib.core.log.pylizLogger import logger
from pylizlib.core.os.filesystem.atomic import AtomicFile

STREAMS = ("stdin", "stdout", "stderr")


@contextmanager
def _capture_streams(directory: Path) -> Iterator[dict[str, BinaryIO]]:
    with ExitStack() as stack:
        yield {name: stack.enter_context((directory / f"{name}.log").open("xb", buffering=0)) for name in STREAMS}


@contextmanager
def _open_log(path: Path) -> Iterator[BinaryIO]:
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = AtomicFile.open_file(path, flags)
    except ValueError as error:
        raise OSError(str(error)) from error
    with os.fdopen(descriptor, "rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
            raise OSError(f"Log is not a regular file: {path}")
        yield source


def read_log_chunk(path: Path, offset: int, limit: int) -> bytes:
    """Read up to limit bytes without loading the complete stream."""
    if offset < 0 or limit < 0:
        raise ValueError("Log offsets and read sizes must be non-negative.")
    with _open_log(path) as source:
        source.seek(offset)
        return source.read(limit)


class RunLogCapture:
    """Write raw command streams to both the command and its parent run."""

    def __init__(self, directory: Path, streams: dict[str, BinaryIO]):
        self.identifier = directory.name
        self._directory = directory
        self._streams = streams

    @contextmanager
    def open_command(self, index: int) -> Iterator[Callable[[str, bytes], None]]:
        """Open a command's stream files and yield a writer for both sets of logs."""
        if index < 0:
            raise ValueError("Command index must be non-negative.")
        directory = self._directory / str(index)
        directory.mkdir(mode=0o700)
        with _capture_streams(directory) as streams:

            def write(name: str, data: bytes) -> None:
                self._streams[name].write(data)
                streams[name].write(data)

            yield write


class RunLogStore:
    """Capture, locate, export and remove run logs below a caller-provided root."""

    def __init__(self, root: Path):
        self.root = root

    @contextmanager
    def capture(self) -> Iterator[RunLogCapture]:
        """Create a private run directory and open its aggregate stream files."""
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        if self.root.is_symlink() or self.root.is_junction():
            raise OSError("The execution log root must be a real directory.")
        directory = Path(mkdtemp(prefix="run-", dir=self.root))
        logger.debug("Created run stream logs run_id=%s", directory.name)
        with _capture_streams(directory) as streams:
            yield RunLogCapture(directory, streams)

    def paths(self, identifier: str, command_index: int | None = None) -> dict[str, Path]:
        """Return stream paths for a valid run identifier and optional command index."""
        if not identifier.startswith("run-") or not identifier[4:].replace("_", "").isalnum() or (command_index is not None and command_index < 0):
            return {}
        directory = self.root / identifier
        if directory.is_symlink() or directory.is_junction() or self.root.is_symlink() or self.root.is_junction():
            return {}
        if command_index is not None:
            directory /= str(command_index)
            if directory.is_symlink() or directory.is_junction():
                return {}
        return {name: directory / f"{name}.log" for name in STREAMS}

    def remove(self, identifier: str) -> bool:
        """Remove one valid run directory and treat already-removed runs as absent."""
        paths = self.paths(identifier)
        if not paths:
            return False
        directory = paths["stdout"].parent
        try:
            rmtree(directory)
        except FileNotFoundError:
            pass
        return True

    def export(self, identifier: str, destination: Path, stream: str | None = None) -> None:
        """Atomically export one stream or a ZIP containing all streams for a run."""
        if destination.resolve().is_relative_to(self.root.resolve()):
            raise OSError("Choose a destination outside the execution logs.")
        paths = self.paths(identifier)
        if not paths or (stream is not None and stream not in paths):
            raise OSError("The requested execution logs are unavailable.")

        temporary = None
        try:
            with NamedTemporaryFile(dir=destination.parent, delete=False) as output:
                temporary = Path(output.name)
                if stream is None:
                    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
                        for name, path in paths.items():
                            with _open_log(path) as source, archive.open(f"{name}.log", "w", force_zip64=True) as entry:
                                copyfileobj(source, entry)
                else:
                    with _open_log(paths[stream]) as source:
                        copyfileobj(source, output)
            temporary.replace(destination)
            logger.info("Run logs exported scope=%s", stream or "all")
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
