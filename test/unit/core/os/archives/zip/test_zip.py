"""ZIP primitives operate on general files without snapshot metadata."""

import os
import stat
import zipfile

import pytest

from pylizlib.core.os.archives.zip import ZipExtractionCancelled, extract_zip, publication
from pylizlib.core.os.archives.zip.publication import write_verified_zip_exclusive
from pylizlib.core.os.archives.zip.validation import validate_zip_archive


def test_verified_exclusive_publication_and_empty_directory_round_trip(tmp_path):
    """A collision preserves the old ZIP and extraction retains empty directories."""
    source = tmp_path / "empty"
    source.mkdir()
    archive = tmp_path / "data.zip"
    write_verified_zip_exclusive(archive, [(source, source.relative_to(tmp_path))])
    original = archive.read_bytes()
    with pytest.raises(FileExistsError):
        write_verified_zip_exclusive(archive, [])
    assert archive.read_bytes() == original
    assert validate_zip_archive(archive).entry_count == 1
    destination = tmp_path / "extracted"
    extract_zip(archive, destination)
    assert (destination / "empty").is_dir()
    assert not list(tmp_path.glob(".backup_*.partial"))


def test_preflight_rejects_traversal_before_creating_destination(tmp_path):
    """A structurally invalid member cannot create an extraction directory."""
    archive = tmp_path / "invalid.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        stream.writestr("../outside", "payload")
    destination = tmp_path / "extracted"
    with pytest.raises(ValueError, match="escapes"):
        extract_zip(archive, destination)
    assert not destination.exists()


def test_extraction_can_be_cancelled_while_copying_a_member(tmp_path):
    archive = tmp_path / "large.zip"
    payload = b"payload" * (1024 * 512)
    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_STORED) as stream:
        stream.writestr("large.bin", payload)

    checks = 0

    def should_cancel():
        nonlocal checks
        checks += 1
        return checks >= 5

    destination = tmp_path / "extracted"
    with pytest.raises(ZipExtractionCancelled, match="cancelled"):
        extract_zip(archive, destination, is_cancelled=should_cancel)

    partial_member = destination / "large.bin"
    assert partial_member.exists()
    assert 0 < partial_member.stat().st_size < len(payload)


def test_verified_zip_accepts_a_deflate_compression_level(tmp_path, monkeypatch):
    source = tmp_path / "payload.txt"
    source.write_text("compression level", encoding="utf-8")
    archive = tmp_path / "configured.zip"
    original_zip_file = publication.zipfile.ZipFile
    written_levels = []

    def recording_zip_file(*args, **kwargs):
        if len(args) > 1 and args[1] == "w":
            written_levels.append(kwargs.get("compresslevel"))
        return original_zip_file(*args, **kwargs)

    monkeypatch.setattr(publication.zipfile, "ZipFile", recording_zip_file)
    write_verified_zip_exclusive(archive, [(source, source.name)], compresslevel=1)

    assert written_levels == [1]
    with original_zip_file(archive) as written_archive:
        assert written_archive.read("payload.txt") == b"compression level"


@pytest.mark.skipif(os.name != "posix", reason="Unix executable bits require POSIX permissions")
def test_extraction_applies_unix_executable_bits_without_special_permissions(tmp_path):
    archive = tmp_path / "permissions.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        for name, creator, mode in (("unix-script", 3, 0o4710), ("unix-text", 3, 0o644), ("other", 0, 0o755)):
            member = zipfile.ZipInfo(name)
            member.create_system = creator
            member.external_attr = (stat.S_IFREG | mode) << 16
            stream.writestr(member, "payload")

    destination = tmp_path / "extracted"
    extract_zip(archive, destination)

    assert (destination / "unix-script").stat().st_mode & 0o7111 == 0o110
    assert (destination / "unix-text").stat().st_mode & 0o111 == 0
    assert (destination / "other").stat().st_mode & 0o111 == 0


@pytest.mark.parametrize("names", [("Doc.txt", "doc.txt"), ("Docs/first", "docs/second")])
def test_zip_extraction_respects_destination_case_rules(tmp_path, names):
    probe = tmp_path / "CaseProbe"
    probe.touch()
    case_insensitive = (tmp_path / "caseprobe").exists()
    archive = tmp_path / "data.zip"
    with zipfile.ZipFile(archive, "w") as stream:
        for index, name in enumerate(names):
            stream.writestr(name, str(index))

    destination = tmp_path / "extracted"
    if case_insensitive:
        with pytest.raises(ValueError, match="collides"):
            extract_zip(archive, destination)
        assert (destination / names[0]).read_text() == "0"
    else:
        extract_zip(archive, destination)
        for index, name in enumerate(names):
            assert (destination / name).read_text() == str(index)
