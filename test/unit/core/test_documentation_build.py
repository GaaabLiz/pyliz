"""Exercise documentation commands and rendering with the declared dev tools."""

import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def test_make_documentation_uses_declared_group_and_google_renderer():
    """The actual Make recipe selects an installed pdoc group and matching style."""
    config = tomllib.loads((ROOT / "pyproject.toml").read_text())
    result = subprocess.run(["make", "--no-print-directory", "-n", "docs"], cwd=ROOT, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    command = shlex.split(result.stdout.replace("\\\n", " "))
    group = command[command.index("--group") + 1]
    assert any(requirement.startswith("pdoc") for requirement in config["dependency-groups"][group])
    assert command[command.index("-d") + 1] == "google"
    assert (ROOT / config["project"]["readme"]).is_file()


def test_filesystem_documentation_renders(tmp_path):
    """Check that the reusable copy API is documented independently."""
    subprocess.run([sys.executable, "-m", "pdoc", "--no-show-source", "-d", "google", "-o", str(tmp_path), "pylizlib.core.os.filesystem.copying"], cwd=ROOT, check=True)
    assert "copy_file_with_sha256" in (tmp_path / "pylizlib/core/os/filesystem/copying.html").read_text()
