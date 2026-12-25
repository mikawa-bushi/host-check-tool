"""stdout on a full disk ends in one line and exit 4; JSON parses in any encoding."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

import pytest
from synth import add_sys_baseline, disk_row, make_db

_GB = 1024**3
_MOUNT = "/data/共有 m²"  # EUC-JP and CP932 have no superscript two


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    folder = tmp_path_factory.mktemp("db")
    folder.chmod(0o755)
    now = time.time()
    store = make_db(folder, hours=3)
    add_sys_baseline(store, hours=3, start_ts=now - 3 * 3600)
    store.buffer(
        "disk_samples",
        [
            disk_row(ts=now - 60 * i, mountpoint=_MOUNT, total=100 * _GB, used=97 * _GB)
            for i in range(10)
        ],
    )
    store.record_event("gap", "1.0s ジョブ m²")
    store.flush(reason="synth")
    store.close()
    return folder / "synth.db"


def _run(db, *args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **env):
    # Not measured: in this folder the child finds no coverage config, and its
    # statement-only data cannot be combined with the branch data.
    inherited = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("COV_CORE", "COVERAGE_"))
    }
    return subprocess.run(
        [sys.executable, "-m", "procdiag.cli", *map(str, args)],
        stdout=stdout,
        stderr=stderr,
        cwd=db.parent,
        env={**inherited, **env},
        timeout=60,
    )


needs_dev_full = pytest.mark.skipif(
    not os.path.exists("/dev/full"), reason="no /dev/full"
)


@needs_dev_full
@pytest.mark.parametrize(
    "args",
    [
        pytest.param(["--help"], id="help"),
        pytest.param(["--version"], id="version"),
        pytest.param(["check", "--help"], id="command-help"),
        pytest.param(["check", "--db", "synth.db"], id="check"),
        pytest.param(["check", "--db", "synth.db", "--format", "html"], id="html"),
        pytest.param(["status", "--db", "synth.db"], id="status"),
        pytest.param(["explain"], id="explain"),
        pytest.param(["export", "--db", "synth.db"], id="export"),
        pytest.param(["export", "--db", "synth.db", "--format", "json"], id="json"),
        pytest.param(["init", "site"], id="init"),
        pytest.param(["record", "--duration", "1s", "--db", "new.db"], id="record"),
    ],
)
def test_a_full_stdout_is_one_error_line_and_exit_4(db, args):
    with open("/dev/full", "w") as full:
        proc = _run(db, *args, stdout=full)
    lines = proc.stderr.decode().splitlines()
    assert proc.returncode == 4, lines
    assert len(lines) == 1 and lines[0].startswith("エラー: 標準出力"), lines


@needs_dev_full
def test_a_log_file_for_both_streams_on_a_full_disk_exits_4(db):
    """``procdiag check >> log 2>&1``: 1 would read as "problems found"."""
    with open("/dev/full", "w") as full:
        proc = _run(db, "check", "--db", db, stdout=full, stderr=full)
    assert proc.returncode == 4


@pytest.mark.parametrize("encoding", ["euc-jp", "cp932", "ascii", "utf-8"])
class TestJson:
    @pytest.mark.parametrize(
        "args",
        [
            pytest.param(["check", "--db", "synth.db"], id="check"),
            pytest.param(["status", "--db", "synth.db"], id="status"),
            pytest.param(["snapshot"], id="snapshot"),
            pytest.param(["doctor", "--db", b"\x8b\xa4/x.db"], id="doctor"),
            pytest.param(
                ["compare", "synth.db", "synth.db", "--before", "..2001-01-01"]
                + ["--after", "2001-01-01.."],
                id="compare",
            ),
        ],
    )
    def test_json_parses_whatever_the_encoding_of_stdout(self, db, args, encoding):
        args = [os.fsdecode(a) for a in args]
        proc = _run(db, *args, "--format", "json", PYTHONIOENCODING=encoding)
        assert b"Traceback" not in proc.stderr
        # Read as UTF-8, the way jq and json.load(sys.stdin) do.
        assert json.loads(proc.stdout.decode("utf-8"))

    def test_a_character_the_encoding_lacks_comes_back(self, db, encoding):
        args = ("check", "--db", db, "--only", "DISK-FULL-01", "--format", "json")
        proc = _run(db, *args, PYTHONIOENCODING=encoding)
        (finding,) = json.loads(proc.stdout.decode("utf-8"))["findings"]
        assert finding["subject"] == _MOUNT
