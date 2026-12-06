"""Atomic exchange primitive used by recoverable file publication."""

import errno
import os

import pytest

from pylizlib.core.os.filesystem import exchange
from pylizlib.core.os.filesystem.exchange import exchange_file


@pytest.mark.skipif(os.name == "nt", reason="Windows uses ReplaceFileW with a separate backup path.")
def test_posix_exchange_swaps_target_and_previous_entries(tmp_path):
    target, previous = tmp_path / "target", tmp_path / "previous"
    target.write_text("original", encoding="utf-8")
    previous.write_text("replacement", encoding="utf-8")

    try:
        exchange_file(target, previous, previous)
    except OSError as error:
        if error.errno in {errno.ENOTSUP, errno.EOPNOTSUPP, errno.EINVAL}:
            pytest.skip(f"Atomic exchange is unavailable: {error}")
        raise

    assert target.read_text(encoding="utf-8") == "replacement"
    assert previous.read_text(encoding="utf-8") == "original"


@pytest.mark.skipif(os.name == "nt", reason="The POSIX staging contract is platform-specific.")
def test_posix_exchange_requires_the_previous_path_to_be_the_replacement(tmp_path):
    target, replacement, previous = (tmp_path / name for name in ("target", "replacement", "previous"))
    target.write_text("original", encoding="utf-8")
    replacement.write_text("new", encoding="utf-8")

    with pytest.raises(ValueError, match="staged at the backup path"):
        exchange_file(target, replacement, previous)

    assert target.read_text(encoding="utf-8") == "original"
    assert replacement.read_text(encoding="utf-8") == "new"


def test_windows_exchange_calls_replace_file_with_the_requested_paths(monkeypatch, tmp_path):
    calls = []

    class NativeFunction:
        def __call__(self, *arguments):
            calls.append(arguments)
            return 1

    class Kernel:
        ReplaceFileW = NativeFunction()

    target, replacement, previous = (tmp_path / name for name in ("target", "replacement", "previous"))
    monkeypatch.setattr(exchange.os, "name", "nt")
    monkeypatch.setattr(exchange.ctypes, "WinDLL", lambda *_args, **_kwargs: Kernel(), raising=False)

    exchange_file(target, replacement, previous)

    assert calls == [(str(target), str(replacement), str(previous), 0, None, None)]


def test_windows_exchange_reports_native_failures(monkeypatch, tmp_path):
    class NativeFunction:
        def __call__(self, *_arguments):
            return 0

    class Kernel:
        ReplaceFileW = NativeFunction()

    target, replacement, previous = (tmp_path / name for name in ("target", "replacement", "previous"))
    monkeypatch.setattr(exchange.os, "name", "nt")
    monkeypatch.setattr(exchange.ctypes, "WinDLL", lambda *_args, **_kwargs: Kernel(), raising=False)
    monkeypatch.setattr(exchange.ctypes, "get_last_error", lambda: 5, raising=False)
    monkeypatch.setattr(exchange.ctypes, "WinError", lambda _error: OSError("native failure"), raising=False)

    with pytest.raises(OSError, match="native failure"):
        exchange_file(target, replacement, previous)
