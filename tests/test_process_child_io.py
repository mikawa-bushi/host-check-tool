"""Each byte a process read or wrote is recorded once.

Linux adds the I/O and the page faults of a child to its parent's counters when
the parent waits for it (``wait_task_zombie`` in kernel/exit.c).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import psutil
import pytest

from procdiag.config import ProcdiagConfig
from procdiag.core.sampler import RunContext
from procdiag.samplers.process import ProcessSampler
from procdiag.storage import TABLE_COLUMNS

MB = 1_000_000
_REAL_PROCESS = psutil.Process


class _Kernel:
    """A process table whose I/O counters behave as Linux's do."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, proc_root: Path) -> None:
        self.proc_root = proc_root
        self._table: dict[int, SimpleNamespace] = {}
        monkeypatch.setattr(psutil, "pids", lambda: list(self._table))
        monkeypatch.setattr(psutil, "Process", self._process)

    def start(self, pid: int, name: str, parent: int = 1) -> None:
        self._table[pid] = SimpleNamespace(
            name=name,
            code_size=4096,
            parent=parent,
            read=0,
            written=0,
            readable=True,
            faults=300,
            children_faults=0,
        )
        self._write_stat(pid)

    def _write_stat(self, pid: int) -> None:
        p = self._table[pid]
        directory = self.proc_root / str(pid)
        directory.mkdir(exist_ok=True)
        (directory / "stat").write_text(
            f"{pid} ({p.name}) S {p.parent} 1 1 0 -1 4194560"
            f" {p.faults} {p.children_faults} 0 0 10 5 0 0 20 0 1 0 100 0 0 0 1 1 0\n"
        )

    def hide_io(self, pid: int) -> None:
        self._table[pid].readable = False

    def exec(self, pid: int, name: str) -> None:
        self._table[pid].name = name
        self._table[pid].code_size += 4096

    def write(self, pid: int, n: int) -> None:
        self._table[pid].written += n

    def read(self, pid: int, n: int) -> None:
        self._table[pid].read += n

    def end(self, pid: int, *, waited_for: bool = True) -> None:
        child = self._table.pop(pid)
        (self.proc_root / str(pid) / "stat").unlink()
        for other, process in self._table.items():
            if process.parent == pid:
                process.parent = 1
                self._write_stat(other)
        if waited_for and child.parent in self._table:
            parent = self._table[child.parent]
            parent.read += child.read
            parent.written += child.written
            parent.children_faults += child.faults + child.children_faults
            self._write_stat(child.parent)

    def _process(self, pid: int) -> MagicMock:
        if pid not in self._table:
            raise psutil.NoSuchProcess(pid)
        proc = MagicMock(spec=_REAL_PROCESS)

        def info() -> SimpleNamespace:
            if pid not in self._table:
                raise psutil.NoSuchProcess(pid)
            return self._table[pid]

        def io() -> SimpleNamespace:
            if not info().readable:
                raise psutil.AccessDenied(pid)
            return SimpleNamespace(read_bytes=info().read, write_bytes=info().written)

        proc.name.side_effect = lambda: info().name
        proc.cmdline.side_effect = lambda: [info().name]
        proc.io_counters.side_effect = io
        proc.status.return_value = "sleeping"
        proc.cpu_percent.return_value = 0.0
        proc.cpu_times.return_value = SimpleNamespace(user=0.0, system=0.0)
        proc.create_time.return_value = 0.0
        proc.memory_info.side_effect = lambda: SimpleNamespace(
            rss=0, text=info().code_size
        )
        proc.num_threads.return_value = 1
        proc.num_fds.return_value = 3
        proc.rlimit.return_value = (1024, 1024)
        return proc


class _Recording:
    """What ``proc_samples`` holds after some scans, in bytes by program."""

    def __init__(self, proc_root: Path) -> None:
        self._names: dict[int, str] = {}
        self._sampler = ProcessSampler(resolve_proc=self._register)
        self._ctx = RunContext(ProcdiagConfig(), proc_root=proc_root)
        self._rows: list[dict] = []

    def _register(self, name: str, hash12: str, sample: str, ts: float) -> int:
        proc_id = len(self._names) + 1
        self._names[proc_id] = name
        return proc_id

    def scan(self) -> None:
        samples = self._sampler.collect(self._ctx)[0]
        columns = TABLE_COLUMNS["proc_samples"]
        self._rows += [dict(zip(columns, row)) for row in samples.rows]

    def _total(self, column: str) -> dict[str, int]:
        total: dict[str, int] = {}
        for row in self._rows:
            if row[column]:
                name = self._names[row["proc_id"]]
                total[name] = total.get(name, 0) + row[column]
        return total

    @property
    def written(self) -> dict[str, int]:
        return self._total("io_write_delta")

    @property
    def read(self) -> dict[str, int]:
        return self._total("io_read_delta")


@pytest.fixture
def kernel(monkeypatch, tmp_path):
    return _Kernel(monkeypatch, tmp_path)


@pytest.fixture
def recording(tmp_path):
    return _Recording(tmp_path)


def test_a_waiting_parent_is_not_charged_with_its_childs_io(kernel, recording):
    kernel.start(10, "backup.sh")
    kernel.start(11, "tar", parent=10)
    recording.scan()
    kernel.write(11, 500 * MB)
    kernel.read(11, 400 * MB)
    recording.scan()
    kernel.end(11)
    recording.scan()

    assert recording.written == {"tar": 500 * MB}
    assert recording.read == {"tar": 400 * MB}


def test_a_childs_io_from_before_the_recording_is_nobodys(kernel, recording):
    kernel.start(10, "backup.sh")
    kernel.start(11, "tar", parent=10)
    kernel.write(11, 300 * MB)
    recording.scan()
    kernel.end(11)
    recording.scan()

    assert recording.written == {}


def test_a_child_started_while_recording_keeps_what_it_wrote_first(kernel, recording):
    kernel.start(10, "backup.sh")
    recording.scan()
    kernel.start(11, "tar", parent=10)
    kernel.write(11, 200 * MB)
    recording.scan()
    kernel.write(11, 50 * MB)
    recording.scan()
    kernel.end(11)
    recording.scan()

    assert recording.written == {"tar": 250 * MB}


def test_a_chain_that_ends_at_once_is_taken_off_the_one_that_stays(kernel, recording):
    kernel.start(9, "cron")
    kernel.start(10, "sh", parent=9)
    kernel.start(11, "backup.sh", parent=10)
    kernel.start(12, "tar", parent=11)
    recording.scan()
    kernel.write(12, 500 * MB)
    recording.scan()
    kernel.end(12)
    kernel.end(11)
    kernel.end(10)
    recording.scan()

    assert recording.written == {"tar": 500 * MB}


def test_what_no_scan_saw_the_child_write_stays_with_the_parent(kernel, recording):
    """A compiler that lives for a second is never scanned; its parent's row is
    the only one that can hold its I/O."""
    kernel.start(10, "make")
    kernel.start(11, "cc", parent=10)
    recording.scan()
    kernel.write(11, 100 * MB)
    recording.scan()
    kernel.write(11, 7 * MB)
    kernel.end(11)
    kernel.start(12, "cc", parent=10)
    kernel.write(12, 20 * MB)
    kernel.end(12)
    recording.scan()

    assert recording.written == {"cc": 100 * MB, "make": 27 * MB}


def test_the_parents_own_io_is_kept(kernel, recording):
    kernel.start(10, "backup.sh")
    kernel.start(11, "tar", parent=10)
    recording.scan()
    kernel.write(11, 500 * MB)
    recording.scan()
    kernel.write(10, 30 * MB)
    kernel.end(11)
    recording.scan()

    assert recording.written == {"tar": 500 * MB, "backup.sh": 30 * MB}


@pytest.mark.parametrize("own", [30 * MB, 800 * MB])
def test_a_parent_that_does_not_wait_loses_none_of_its_own_io(kernel, recording, own):
    """With SIGCHLD ignored the kernel drops the child's counters."""
    kernel.start(10, "server")
    kernel.start(11, "worker", parent=10)
    recording.scan()
    kernel.write(11, 500 * MB)
    recording.scan()
    kernel.write(10, own)
    kernel.end(11, waited_for=False)
    recording.scan()

    assert recording.written == {"worker": 500 * MB, "server": own}


@pytest.mark.parametrize("own", [0, 800 * MB])
def test_an_orphans_io_is_not_taken_off_the_grandparent(kernel, recording, own):
    """The orphan goes to init, so the grandparent takes over its child's I/O only."""
    kernel.start(9, "login.sh")
    kernel.start(10, "build.sh", parent=9)
    kernel.start(11, "daemon", parent=10)
    kernel.write(10, 2000 * MB)  # before the recording
    recording.scan()
    kernel.write(11, 40 * MB)
    recording.scan()
    kernel.write(9, own)
    kernel.end(10)
    kernel.end(11)
    recording.scan()

    assert recording.written == {"daemon": 40 * MB} | ({"login.sh": own} if own else {})


def test_a_chain_is_followed_through_a_process_that_cannot_be_read(kernel, recording):
    kernel.start(10, "job.sh")
    kernel.start(11, "sudo", parent=10)
    kernel.hide_io(11)
    kernel.start(12, "tar", parent=11)
    recording.scan()
    kernel.write(12, 500 * MB)
    recording.scan()
    kernel.end(12)
    kernel.end(11)
    recording.scan()

    assert recording.written == {"tar": 500 * MB}


def test_the_io_of_a_child_that_cannot_be_read_stays_with_the_parent(kernel, recording):
    kernel.start(10, "backup.sh")
    kernel.start(11, "sudo", parent=10)
    kernel.hide_io(11)
    recording.scan()
    kernel.write(11, 500 * MB)
    recording.scan()
    kernel.end(11)
    recording.scan()

    assert recording.written == {"backup.sh": 500 * MB}


def test_a_program_started_with_exec_keeps_the_bytes_of_its_first_scan(
    kernel, recording
):
    kernel.start(10, "start.sh")
    recording.scan()
    kernel.exec(10, "server")
    for _ in range(6):
        kernel.write(10, 10 * MB)
        recording.scan()

    assert recording.written == {"server": 60 * MB}
