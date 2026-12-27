"""Keep machine-wide Pyliz state private to one pytest session."""

from pathlib import Path

import pytest

from pylizlib.core.os.snap.storage import retained_originals


@pytest.fixture(scope="session", autouse=True)
def isolate_shared_retained_originals(tmp_path_factory):
    """Share retained state between catalogues in a test, never with the user home."""
    original = retained_originals.shared_registry_path
    shared = tmp_path_factory.mktemp("pyliz-shared-state") / Path(retained_originals.SHARED_RETAINED_ORIGINALS_FILENAME)
    retained_originals.shared_registry_path = lambda: shared
    yield
    retained_originals.shared_registry_path = original
