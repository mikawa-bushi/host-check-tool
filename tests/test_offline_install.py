"""``install.sh`` of the offline bundle leaves the version it carries installed.

The bundle is built by ``bin/build_wheelhouse.sh`` itself; only its two ``pip``
calls, which need the network, are replaced by one that writes a tiny wheel.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytest.importorskip("ensurepip")

BUILD = Path(__file__).resolve().parent.parent / "bin" / "build_wheelhouse.sh"

# ``python -m pip wheel ... --wheel-dir OUT .`` / ``python -m pip download ...``
FAKE_PIP = """#!/bin/sh
[ "$3" = wheel ] && cp "$FAKE_WHEEL" "$6"/
exit 0
"""


def _wheel(folder: Path, version: str, says: str) -> Path:
    folder.mkdir()
    path = folder / f"host_check_tool-{version}-py3-none-any.whl"
    info = f"host_check_tool-{version}.dist-info"
    files = {
        "procdiag/__init__.py": "",
        "procdiag/cli.py": f"def main():\n    print({says!r})\n",
        f"{info}/METADATA": (
            f"Metadata-Version: 2.1\nName: host-check-tool\nVersion: {version}\n"
        ),
        f"{info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: test\n"
            "Root-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{info}/entry_points.txt": "[console_scripts]\nprocdiag=procdiag.cli:main\n",
    }
    with zipfile.ZipFile(path, "w") as zf:
        for name, text in files.items():
            zf.writestr(name, text)
        record = "".join(f"{name},,\n" for name in [*files, f"{info}/RECORD"])
        zf.writestr(f"{info}/RECORD", record)
    return path


@pytest.fixture()
def host(tmp_path):
    """Install a bundle that carries *version*; return what procdiag then says."""
    home = tmp_path / "home"
    bin_dir = tmp_path / "bin"
    home.mkdir()
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    fake_pip = tmp_path / "fake-pip"
    fake_pip.write_text(FAKE_PIP)
    fake_pip.chmod(0o755)
    env = {"HOME": str(home), "PATH": f"{bin_dir}:/usr/bin:/bin"}

    def run(*cmd, **extra):
        done = subprocess.run(
            [str(c) for c in cmd],
            env={**env, **extra},
            capture_output=True,
            text=True,
            timeout=100,
        )
        assert done.returncode == 0, done.stdout + done.stderr
        return done.stdout

    def install(name: str, version: str, says: str) -> str:
        site = tmp_path / name
        (site / "bin").mkdir(parents=True)
        shutil.copy(BUILD, site / "bin")
        wheel = _wheel(site / "src", version, says)
        run(
            "bash",
            site / "bin" / BUILD.name,
            PYTHON=str(fake_pip),
            FAKE_WHEEL=str(wheel),
        )
        (bundle,) = (p for p in site.glob("procdiag-wheelhouse-*") if p.is_dir())
        shown = run(bundle / "install.sh")
        installed = run(home / "procdiag-venv" / "bin" / "procdiag").strip()
        assert installed in shown, "install.sh shows what is installed"
        return installed

    return install


def test_installing_over_another_version_replaces_it(host):
    assert host("a", "0.6.0", "old") == "old"
    assert host("b", "0.7.0", "new") == "new"
    # A rebuilt bundle carries the same number until the next release.
    assert host("c", "0.7.0", "rebuilt") == "rebuilt"
    assert host("d", "0.6.0", "back to old") == "back to old"
