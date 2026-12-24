"""Safe staged publication for text edits."""

import os

import pytest

from pylizlib.core.data.structured_text import StructuredTextError
from pylizlib.core.data.text.replacement import TextReplacementLimitError
from pylizlib.core.os.filesystem import text_replacement
from pylizlib.core.os.filesystem.text_replacement import (
    PartialReplacementError,
    PublicationError,
    plan_replacement,
    replace_text_files,
)


def test_replacement_retains_the_original_bytes_and_encoding(tmp_path):
    target = tmp_path / "settings.txt"
    original = b"\xef\xbb\xbfmode=old\r\n"
    target.write_bytes(original)

    [change] = replace_text_files([target], lambda text: text.replace("old", "new"), max_size=128)

    assert target.read_bytes() == b"\xef\xbb\xbfmode=new\r\n"
    assert change.path == target
    assert change.recovery_path.read_bytes() == original
    assert change.recovery_path.parent.name.startswith(".pyliz-replacement-")


def test_unchanged_files_are_not_published_or_backed_up(tmp_path):
    target = tmp_path / "settings.txt"
    target.write_text("same", encoding="utf-8")

    assert replace_text_files([target], lambda text: text, max_size=16) == ()
    assert target.read_text(encoding="utf-8") == "same"
    assert list(tmp_path.iterdir()) == [target]


def test_confirmation_rejects_a_replaced_file_at_the_same_path(tmp_path):
    target = tmp_path / "settings.txt"
    target.write_text("before", encoding="utf-8")
    [confirmed] = plan_replacement([target])
    staged = tmp_path / "other.txt"
    staged.write_text("external", encoding="utf-8")
    staged.replace(target)

    with pytest.raises(StructuredTextError, match="target file changed"):
        replace_text_files([target], lambda text: text + "!", max_size=64, confirmed_targets=[confirmed])
    assert target.read_text(encoding="utf-8") == "external"


def test_confirmation_rejects_a_different_target_list(tmp_path):
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("one", encoding="utf-8")
    second.write_text("two", encoding="utf-8")
    confirmed = plan_replacement([first])

    with pytest.raises(StructuredTextError, match="target files changed"):
        replace_text_files([second], lambda text: text + "!", max_size=64, confirmed_targets=confirmed)
    assert first.read_text(encoding="utf-8") == "one"
    assert second.read_text(encoding="utf-8") == "two"


def test_protected_targets_and_oversized_files_are_rejected_before_publication(tmp_path):
    protected = tmp_path / "protected"
    protected.mkdir()
    target = protected / "settings.txt"
    target.write_text("old", encoding="utf-8")

    with pytest.raises(StructuredTextError, match="protected paths"):
        replace_text_files([target], lambda text: "new", max_size=16, protected=[protected])
    with pytest.raises(TextReplacementLimitError):
        replace_text_files([target], lambda text: "new", max_size=2)
    assert target.read_text(encoding="utf-8") == "old"
    assert list(protected.iterdir()) == [target]


def test_a_failed_preflight_never_publishes_any_file(tmp_path):
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")

    def transform(text):
        if text == "second":
            raise StructuredTextError("invalid replacement")
        return text + "!"

    with pytest.raises(PartialReplacementError) as error:
        replace_text_files([first, second], transform, max_size=64)

    assert error.value.path == second
    assert error.value.changes == ()
    assert first.read_text(encoding="utf-8") == "first"
    assert second.read_text(encoding="utf-8") == "second"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["first.txt", "second.txt"]


def test_partial_publication_reports_prior_changes_and_keeps_recovery(tmp_path, monkeypatch):
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("first", encoding="utf-8")
    second.write_text("second", encoding="utf-8")
    publish = text_replacement._publish_file

    def fail_second(item, max_size, recovery_prefix):
        if item.path == second:
            raise OSError("simulated publication failure")
        return publish(item, max_size, recovery_prefix)

    monkeypatch.setattr(text_replacement, "_publish_file", fail_second)
    with pytest.raises(PartialReplacementError) as error:
        replace_text_files([first, second], lambda text: text + "!", max_size=64)

    [change] = error.value.changes
    assert change.path == first
    assert change.recovery_path.read_text(encoding="utf-8") == "first"
    assert first.read_text(encoding="utf-8") == "first!"
    assert second.read_text(encoding="utf-8") == "second"


@pytest.mark.skipif(os.name == "nt", reason="Windows sharing flags prevent this open-handle race.")
def test_late_write_to_open_original_is_preserved_after_publication_conflict(tmp_path, monkeypatch):
    target = tmp_path / "settings.txt"
    target.write_text("original", encoding="utf-8")
    exchange = text_replacement.exchange_file

    with target.open("r+b") as editor:

        def exchange_then_write(path, replacement, previous):
            exchange(path, replacement, previous)
            editor.seek(0)
            editor.write(b"late save")
            editor.truncate()
            editor.flush()

        monkeypatch.setattr(text_replacement, "exchange_file", exchange_then_write)
        with pytest.raises(PublicationError) as error:
            replace_text_files([target], lambda text: "published", max_size=64)

    assert error.value.published is True
    assert target.read_text(encoding="utf-8") == "published"
    assert error.value.recovery_path.read_bytes() == b"late save"


def test_linked_targets_are_rejected_before_any_publication(tmp_path):
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("original", encoding="utf-8")
    try:
        os.link(first, second)
    except OSError as error:
        pytest.skip(f"Hard links are unavailable: {error}")

    with pytest.raises(StructuredTextError, match="linked to the same data"):
        replace_text_files([first, second], lambda text: "changed", max_size=64)
    assert first.read_text(encoding="utf-8") == "original"
    assert second.read_text(encoding="utf-8") == "original"


def test_planning_rejects_symlink_targets(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("contents", encoding="utf-8")
    link = tmp_path / "link.txt"
    try:
        link.symlink_to(target)
    except OSError as error:
        pytest.skip(f"Symlinks are unavailable: {error}")

    with pytest.raises((OSError, ValueError)):
        plan_replacement([link])


def test_publication_observer_receives_staged_and_original_identities(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("old")
    observed = []

    def before(intent):
        assert intent.path.read_text() == "old"
        assert intent.staged_path.read_text() == "new"
        assert os.path.samestat(intent.original, target.stat())
        assert os.path.samestat(intent.staged, intent.staged_path.stat())
        observed.append(intent)

    [change] = replace_text_files([target], lambda _: "new", max_size=64, before_publish=before)
    assert len(observed) == 1
    assert observed[0].recovery_path == change.recovery_path
    assert target.read_text() == "new"
    assert change.recovery_path.read_text() == "old"


def test_publication_observer_can_cancel_before_exchange(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("old")

    def stop(_intent):
        raise ValueError("cancelled")

    with pytest.raises(ValueError, match="cancelled"):
        replace_text_files([target], lambda _: "new", max_size=64, before_publish=stop)
    assert target.read_text() == "old"


def test_publication_observer_runtime_error_cleans_staging_and_recovery_directory(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("old")

    def reject(_intent):
        raise RuntimeError("observer failed")

    with pytest.raises(RuntimeError, match="observer failed"):
        replace_text_files([target], lambda _: "new", max_size=64, before_publish=reject)

    assert target.read_text() == "old"
    assert list(tmp_path.iterdir()) == [target]


def test_batch_observer_runtime_error_reports_prior_publications_without_leaking_stage(tmp_path):
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("first")
    second.write_text("second")

    def reject_second(intent):
        if intent.path == second:
            raise RuntimeError("observer failed")

    with pytest.raises(PartialReplacementError) as error:
        replace_text_files([first, second], lambda text: text + "!", max_size=64, before_publish=reject_second)

    [change] = error.value.changes
    assert isinstance(error.value.cause, RuntimeError)
    assert first.read_text() == "first!"
    assert change.recovery_path.read_text() == "first"
    assert second.read_text() == "second"
    recovery_directories = [path for path in tmp_path.iterdir() if path.is_dir()]
    assert recovery_directories == [change.recovery_path.parent]
    assert not list(change.recovery_path.parent.glob("*second.txt"))


def test_publication_observer_rechecks_target_after_callback(tmp_path):
    target = tmp_path / "file.txt"
    target.write_text("old")

    def concurrent_change(_intent):
        target.write_text("another writer")

    with pytest.raises(ValueError, match="changed"):
        replace_text_files([target], lambda _: "new", max_size=64, before_publish=concurrent_change)
    assert target.read_text() == "another writer"
