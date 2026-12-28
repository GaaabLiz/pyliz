import hashlib

import pytest

from pylizlib.core.os.filesystem.copying import copy_file_with_sha256
from pylizlib.core.os.filesystem.fingerprints import fingerprint_file
from pylizlib.core.os.filesystem.reading import read_stable_bytes
from pylizlib.core.os.filesystem.tree import tree_size_bytes


@pytest.mark.parametrize("size", [0, 2**20 + 1])
def test_copy_and_verify(tmp_path, size):
    source = tmp_path / "source"
    target = tmp_path / "target"
    data = b"x" * size
    source.write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    assert copy_file_with_sha256(source, target) == (size, digest)
    assert read_stable_bytes(target) == data
    assert fingerprint_file(target) == digest
    assert tree_size_bytes(tmp_path) == 2 * size
    with pytest.raises(FileExistsError):
        copy_file_with_sha256(source, target)
    assert target.read_bytes() == data


def test_fingerprint_rejects_replaced_entry(tmp_path):
    source = tmp_path / "source"
    source.touch()
    previous = source.lstat()
    source.rename(tmp_path / "old")
    source.touch()
    with pytest.raises(OSError, match="changed"):
        fingerprint_file(source, expected=previous)
    with pytest.raises(ValueError):
        fingerprint_file(tmp_path)
