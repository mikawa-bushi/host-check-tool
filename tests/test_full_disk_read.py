"""A DB on a full disk can be read after the recorder stopped.

SQLite creates a ``-shm`` file to read a WAL database, which a full disk refuses,
just when the recording is needed to see what filled it.  No disk is filled here:
a file size limit makes every write to a file fail the same way, and the disk
says that it has no room.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tarfile
import time
from pathlib import Path

import pytest
from click.testing import CliRunner
from synth import add_sys_baseline, make_db

from procdiag.cli import cli
from procdiag.storage import Storage


@pytest.fixture()
def db(tmp_path) -> Path:
    folder = tmp_path / "rec"
    folder.mkdir()
    store = make_db(folder, hours=3)
    add_sys_baseline(store, hours=3)
    store.close()
    return folder / "synth.db"


def _names(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir())


_ON_FULL_DISK = """
import os, resource, sys
room = int(sys.argv.pop(1))
hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
resource.setrlimit(resource.RLIMIT_FSIZE, (room, hard))
statvfs = os.statvfs
def full(path):
    fields = list(statvfs(path))
    fields[3] = fields[4] = 0  # f_bfree, f_bavail
    return os.statvfs_result(fields)
os.statvfs = full
from procdiag.cli import main
main()
"""


def _run_on_full_disk(*args, room=0):
    """Run the CLI while no file can grow past *room* bytes."""
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("COV_CORE", "COVERAGE_"))
    }
    return subprocess.run(
        [sys.executable, "-c", _ON_FULL_DISK, str(room), *map(str, args)],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )


# 0: not one byte; 16384: the disk fills while SQLite writes the 32 KiB file.
@pytest.mark.parametrize("room", [0, 16384])
@pytest.mark.parametrize("command", ["status", "check", "export"])
def test_a_stopped_recording_is_read_as_if_there_were_room(db, command, room):
    expected = CliRunner().invoke(cli, [command, "--db", str(db)])

    proc = _run_on_full_disk(command, "--db", db, room=room)

    assert proc.returncode == expected.exit_code, proc.stderr
    assert proc.returncode != 4
    if command == "export":
        assert proc.stdout.splitlines() == expected.stdout.splitlines()
    assert _names(db.parent) == ["synth.db"]


@pytest.mark.parametrize("command", ["status", "bundle"])
def test_a_folder_that_takes_no_new_file_does_not_matter(db, command, tmp_path):
    """No inode left: the ``-shm`` cannot even be created."""
    Path(f"{db}-shm").symlink_to("nowhere")
    out = tmp_path / "b.tar.gz"
    args = ["--out", str(out)] if command == "bundle" else []

    result = CliRunner().invoke(cli, [command, "--db", str(db), *args])

    assert result.exit_code == 0, result.output
    if command == "bundle":
        with tarfile.open(out) as tar:
            assert any(n.endswith("/procdiag.db") for n in tar.getnames())


def _stop_without_closing(db: Path, folder: Path, *, shm: bool) -> Path:
    """A copy of *db* as a crash leaves it: its newest event is only in the -wal."""
    recorder = Storage(db)
    recorder.record_event("gap", "最後の記録")
    folder.mkdir()
    for suffix in ("", "-wal", *(["-shm"] if shm else [])):
        shutil.copy(f"{db}{suffix}", folder / f"synth.db{suffix}")
    recorder.close()
    return folder / "synth.db"


def test_what_waits_in_the_wal_is_shown(db, tmp_path):
    crashed = _stop_without_closing(db, tmp_path / "crashed", shm=True)
    wal = Path(f"{crashed}-wal").read_bytes()

    # SQLite empties a ``-shm`` nobody holds and fills it again in the same place.
    proc = _run_on_full_disk("status", "--db", crashed, room=32768)

    assert proc.returncode == 0, proc.stderr
    assert "最後の記録" in proc.stdout
    assert Path(f"{crashed}-wal").read_bytes() == wal


@pytest.mark.parametrize("through_link", [False, True])
def test_a_wal_that_cannot_be_read_is_an_error_not_old_data(db, tmp_path, through_link):
    crashed = _stop_without_closing(db, tmp_path / "crashed", shm=False)
    wal = Path(f"{crashed}-wal").read_bytes()
    given = crashed
    if through_link:
        given = tmp_path / "link.db"
        given.symlink_to(crashed)

    proc = _run_on_full_disk("status", "--db", given)

    assert proc.returncode == 4
    assert proc.stdout == ""
    assert "-wal ごと" in proc.stderr
    assert Path(f"{crashed}-wal").read_bytes() == wal


def test_a_long_recording_needs_no_room_for_sorting(tmp_path):
    """SQLite puts a large sort in a temporary file, often on the same disk."""
    store = make_db(tmp_path, hours=28)
    store.conn.execute(
        "WITH RECURSIVE s(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM s LIMIT 100000) "
        "INSERT INTO sys_samples (ts, cpu_total) SELECT ? - i, 10.0 FROM s",
        (time.time(),),
    )
    store.conn.commit()
    store.close()

    proc = _run_on_full_disk("check", "--db", tmp_path / "synth.db")

    assert proc.returncode in (0, 1, 2), proc.stderr
