import pytest

from pylizlib.core.os.filesystem.atomic import AtomicFile


def test_publication_hook_can_veto_final_replace(tmp_path):
    target = tmp_path / "live"
    target.write_bytes(b"old")
    calls = []

    class GuardedFile(AtomicFile):
        @classmethod
        def before_replace(cls, source, destination):
            calls.append(destination)
            if destination == target:
                raise PermissionError("rejected")

    with pytest.raises(PermissionError, match="rejected"):
        GuardedFile.write_bytes(target, b"new")
    assert target.read_bytes() == b"old"
    assert calls == [AtomicFile.previous_path(target), target]
