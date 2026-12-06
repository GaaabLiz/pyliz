"""Private execution log capture, bounded reads, export and cleanup."""

from zipfile import ZipFile

import pytest

from pylizlib.core.log.run_logs import RunLogStore, read_log_chunk


def test_capture_writes_aggregate_and_per_command_raw_streams(tmp_path):
    store = RunLogStore(tmp_path / "Logs")
    with store.capture() as run:
        with run.open_command(0) as write:
            write("stdout", b"first ")
            write("stderr", b"warning\xff")
        with run.open_command(1) as write:
            write("stdout", b"second")

    aggregate = store.paths(run.identifier)
    first = store.paths(run.identifier, 0)
    second = store.paths(run.identifier, 1)
    assert aggregate["stdout"].read_bytes() == b"first second"
    assert aggregate["stderr"].read_bytes() == b"warning\xff"
    assert aggregate["stdin"].read_bytes() == b""
    assert first["stdout"].read_bytes() == b"first "
    assert first["stderr"].read_bytes() == b"warning\xff"
    assert second["stdout"].read_bytes() == b"second"


def test_read_log_chunk_is_bounded_and_rejects_negative_arguments(tmp_path):
    store = RunLogStore(tmp_path / "Logs")
    with store.capture() as run:
        with run.open_command(0) as write:
            write("stdout", b"0123456789")
    path = store.paths(run.identifier)["stdout"]

    assert read_log_chunk(path, 3, 4) == b"3456"
    assert read_log_chunk(path, 10, 4) == b""
    with pytest.raises(ValueError, match="non-negative"):
        read_log_chunk(path, -1, 1)
    with pytest.raises(ValueError, match="non-negative"):
        read_log_chunk(path, 0, -1)


def test_export_writes_raw_stream_or_zip_and_rejects_unsafe_destinations(tmp_path):
    store = RunLogStore(tmp_path / "Logs")
    with store.capture() as run:
        with run.open_command(0) as write:
            write("stdout", b"output")
            write("stderr", b"diagnostic")
    archive_path = tmp_path / "run.zip"
    store.export(run.identifier, archive_path)
    with ZipFile(archive_path) as archive:
        assert set(archive.namelist()) == {"stdin.log", "stdout.log", "stderr.log"}
        assert archive.read("stdout.log") == b"output"
        assert archive.read("stderr.log") == b"diagnostic"
        assert archive.read("stdin.log") == b""

    stream_path = tmp_path / "stderr.log"
    store.export(run.identifier, stream_path, "stderr")
    assert stream_path.read_bytes() == b"diagnostic"
    with pytest.raises(OSError, match="outside the execution logs"):
        store.export(run.identifier, store.root / "nested.zip")
    with pytest.raises(OSError, match="unavailable"):
        store.export(run.identifier, tmp_path / "unknown.log", "unknown")
    with pytest.raises(OSError):
        store.export("run-missing", tmp_path / "missing.zip")


def test_paths_and_removal_reject_invalid_run_identifiers(tmp_path):
    store = RunLogStore(tmp_path / "Logs")
    with store.capture() as run:
        with run.open_command(0) as write:
            write("stdout", b"retained")

    assert store.paths("../outside") == {}
    assert store.paths(run.identifier, -1) == {}
    assert store.remove("../outside") is False
    assert store.paths(run.identifier)["stdout"].exists()
    assert store.remove(run.identifier) is True
    assert store.remove(run.identifier) is True
    assert store.paths(run.identifier)["stdout"].exists() is False


def test_log_reader_does_not_follow_symlinked_streams(tmp_path):
    store = RunLogStore(tmp_path / "Logs")
    with store.capture() as run:
        with run.open_command(0) as write:
            write("stdout", b"safe")
    paths = store.paths(run.identifier)
    external = tmp_path / "outside.log"
    external.write_bytes(b"outside")
    paths["stdout"].unlink()
    try:
        paths["stdout"].symlink_to(external)
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")

    with pytest.raises(OSError):
        read_log_chunk(paths["stdout"], 0, 10)
    assert external.read_bytes() == b"outside"


def test_capture_rejects_a_symlinked_log_root(tmp_path):
    real_root = tmp_path / "real"
    real_root.mkdir()
    link = tmp_path / "linked"
    try:
        link.symlink_to(real_root, target_is_directory=True)
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")

    with pytest.raises(OSError, match="real directory"):
        with RunLogStore(link).capture():
            pytest.fail("A symlinked root must never capture logs")
    assert list(real_root.iterdir()) == []
