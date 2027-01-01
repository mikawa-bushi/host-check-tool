"""A process keeps its program when it changes its title, and not when it execs.

The processes are real ones.  A program that rewrites its own title (postgres,
nginx, celery, ``$0`` of Perl) changes the name and the command line, as ``exec``
does.  ``/proc`` hides some fields of another user's process, which is the usual
case for a recorder that is not root, so both are checked with and without them.
"""

from __future__ import annotations

import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path

import psutil
import pytest
from click.testing import CliRunner

from procdiag.cli import cli
from procdiag.config import ProcdiagConfig
from procdiag.core.sampler import RunContext
from procdiag.samplers import process
from procdiag.samplers.process import ProcessSampler
from procdiag.storage import TABLE_COLUMNS, Storage, make_row

# Rewrites its name and argv like setproctitle, for each line it reads.
_TITLED = """
import ctypes, sys
fields = open("/proc/self/stat").read().rpartition(")")[2].split()
start, end = int(fields[45]), int(fields[46])
libc = ctypes.CDLL(None)
kept = []
print("ready", flush=True)
for line in sys.stdin:
    title = line.strip().encode()
    kept.append(bytearray(b"x") * (1 << 20))
    libc.prctl(15, title, 0, 0, 0)
    ctypes.memset(start, 0, end - start)
    ctypes.memmove(start, title, min(len(title), end - start - 1))
    print("ok", flush=True)
"""
_SPIN = """
import time
print("ready", flush=True)
while time.process_time() < 0.5:
    pass
print("done", flush=True)
time.sleep(60)
"""
_IDLE = 'print("ready", flush=True); input()'
_JOBS = ("send_mail", "resize_image", "sync_orders", "build_report", "export_csv")


@contextmanager
def _running(*argv: str):
    child = subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert child.stdout.readline() == "ready\n"
        yield child
    finally:
        child.kill()
        child.communicate()


def _tell(child: subprocess.Popen, line: str) -> None:
    child.stdin.write(line + "\n")
    child.stdin.flush()
    assert child.stdout.readline()


class _Recording:
    """Scans of chosen processes into a real DB."""

    def __init__(self, monkeypatch, tmp_path: Path) -> None:
        self.db = tmp_path / "d.db"
        self.store = Storage(self.db)
        self.now = time.time()
        self.pids: list[int] = []
        self.proc = Path("/proc")
        self.hides_addresses = False
        self._proc_root = tmp_path / "proc"
        self._sampler = ProcessSampler(self.store.proc_id_for)
        monkeypatch.setattr(psutil, "pids", lambda: self.pids)
        monkeypatch.setattr(process.time, "time", lambda: self.now)

    def scan(self, n: int = 1) -> None:
        for _ in range(n):
            context = RunContext(ProcdiagConfig(), proc_root=self._proc())
            for batch in self._sampler.collect(context):
                self.store.buffer(batch.table, batch.rows)
            self.store.buffer("sys_samples", [_sys_row(self.now)])
            self.now += 10
        self.store.flush()

    def _proc(self) -> Path:
        """``/proc``, or what a user who may not trace the processes reads there."""
        if not self.hides_addresses:
            return self.proc
        for pid in self.pids:
            head, _, rest = Path(f"/proc/{pid}/stat").read_text().rpartition(")")
            fields = rest.split()
            fields[23:27] = ["1", "1", "0", "0"]  # startcode .. kstkesp
            (self._proc_root / str(pid)).mkdir(parents=True, exist_ok=True)
            stat = self._proc_root / str(pid) / "stat"
            stat.write_text(f"{head}) {' '.join(fields)}\n")
        return self._proc_root

    def samples(self, column: str = "cmdline_sample") -> list:
        rows = self.store.conn.execute(
            f"SELECT {column} FROM proc_samples JOIN proc_registry USING (proc_id)"
            " ORDER BY ts"
        )
        return [value for (value,) in rows]

    def programs(self) -> list[str]:
        rows = self.store.conn.execute("SELECT cmdline_sample FROM proc_registry")
        return [value for (value,) in rows]


def _sys_row(ts: float) -> tuple:
    zeros = dict.fromkeys(TABLE_COLUMNS["sys_samples"], 0)
    return make_row("sys_samples", **{**zeros, "ts": ts})


@pytest.fixture
def recording(monkeypatch, tmp_path):
    recording = _Recording(monkeypatch, tmp_path)
    yield recording
    recording.store.close()


@pytest.fixture(params=["own", "another user's"])
def record(request, recording):
    """Scan a child as its owner, and as a user from whom /proc hides its addresses."""
    recording.hides_addresses = request.param != "own"
    return recording


def test_check_reports_the_leak_of_a_program_that_keeps_changing_its_title(record):
    record.now -= 8 * 3600
    with _running(sys.executable, "-c", _TITLED, "x" * 60) as child:
        record.pids = [child.pid]
        for i in range(8 * 60 // 2):  # every two minutes the next job, and 1 MB more
            _tell(child, f"worker: {_JOBS[i % 5]} {chr(97 + i % 26)}")
            record.scan(12)
    record.store.rollup_incremental()

    assert len(record.programs()) == 1
    output = CliRunner().invoke(cli, ["check", "--db", str(record.db)]).output
    assert "MEM-LEAK-01" in output
    assert f"PID {child.pid}" in output


def test_a_title_that_settles_once_does_not_make_another_program(record):
    with _running(sys.executable, "-c", _TITLED, "x" * 60) as child:
        record.pids = [child.pid]
        record.scan(7)
        _tell(child, "worker: ready")
        record.scan(14)

    assert len(record.programs()) == 1


def test_a_start_script_that_execs_is_recorded_as_the_program_it_becomes(record):
    script = 'echo ready; read go; exec "$@"'
    with _running(
        "sh", "-c", script, "start.sh", sys.executable, "-c", _TITLED, "x" * 60
    ) as child:
        record.pids = [child.pid]
        record.scan()
        _tell(child, "go")
        record.scan()
        for job in _JOBS:  # and then sets its title, as gunicorn does
            _tell(child, f"worker: {job}")
            record.scan(7)

    names = record.samples("name")
    assert names[0] == "sh"
    assert len(set(names[1:])) == 1 and names[1] != "sh"
    assert len(record.programs()) == 2


def test_exec_of_the_same_interpreter_is_seen_for_an_own_process(recording):
    """``python start.py`` that becomes ``python app.py`` keeps its name."""
    start = (
        "import os, sys; print('ready', flush=True); input();"
        " os.execv(sys.executable, [sys.executable, '-c', sys.argv[1], 'app'])"
    )
    app = "print('ready', flush=True); input()"
    with _running(sys.executable, "-c", start, app) as child:
        recording.pids = [child.pid]
        recording.scan()
        _tell(child, "go")
        recording.scan()

    before, after = recording.samples()
    assert before != after
    assert after.endswith(" app")


def test_a_pid_used_again_between_two_scans_is_another_process(
    recording, monkeypatch, tmp_path
):
    """Two real processes take turns behind one PID of a /proc made of links."""
    recording.proc = tmp_path / "links"
    recording.proc.mkdir()
    (recording.proc / "stat").symlink_to("/proc/stat")
    monkeypatch.setattr(psutil, "PROCFS_PATH", str(recording.proc))
    with _running(sys.executable, "-c", _SPIN) as first:
        # The second one starts later, as the next owner of a PID does.
        assert first.stdout.readline() == "done\n"
        with _running(sys.executable, "-c", _IDLE) as second:
            recording.pids = [first.pid]
            slot = recording.proc / str(first.pid)
            slot.symlink_to(f"/proc/{first.pid}")
            recording.scan(2)
            slot.unlink()
            slot.symlink_to(f"/proc/{second.pid}")
            recording.scan(3)

    assert all(cpu is None or cpu >= 0 for cpu in recording.samples("cpu_pct"))
    # The end of a long command line is not recorded.
    spins = ["process_time" in cmdline for cmdline in recording.samples()]
    assert spins == [True] * 2 + [False] * (len(spins) - 2)
    assert len(spins) >= 4
