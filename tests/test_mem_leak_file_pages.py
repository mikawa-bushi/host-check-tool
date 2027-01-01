"""MEM-LEAK-01 judges the memory a process holds, not the files it has read.

The pages of a mapped file count in RSS, and the kernel drops them when it
needs memory.  ``/proc/<pid>/status`` tells them apart (``RssFile``).
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Callable
from unittest.mock import MagicMock

import psutil
import pytest

from procdiag.config import ProcdiagConfig
from procdiag.core import Window
from procdiag.core.sampler import RunContext
from procdiag.diagnosis.memory import MemLeakRule
from procdiag.samplers.process import ProcessSampler
from procdiag.storage import Storage

MiB = 1024 * 1024
MINUTES = 7 * 60
START = 1_700_000_000 // 60 * 60.0
_REAL_PROCESS = psutil.Process

# Bytes of anonymous, file and shared memory, by the minute.
Memory = Callable[[int], tuple[int, int, int]]


def _status(anon: int, file: int, shmem: int) -> str:
    kb = [n // 1024 for n in (anon + file + shmem, anon, file, shmem)]
    names = ("VmRSS", "RssAnon", "RssFile", "RssShmem")
    lines = [f"{name}:\t{n:8d} kB" for name, n in zip(names, kb)]
    return "\n".join(["Name:\tworker", *lines, "Threads:\t1", ""])


def _record(
    store: Storage,
    monkeypatch: pytest.MonkeyPatch,
    proc_root: Path,
    memory: Memory,
    status: Callable[[int, int, int], str] = _status,
) -> None:
    """Scan a process every minute for seven hours."""
    pid = 4321
    (proc_root / str(pid)).mkdir(parents=True)
    minute = 0
    proc = MagicMock(spec=_REAL_PROCESS)
    proc.name.return_value = "worker"
    proc.cmdline.return_value = ["worker"]
    proc.status.return_value = "sleeping"
    proc.cpu_percent.return_value = 0.0
    proc.cpu_times.return_value = SimpleNamespace(user=0.0, system=0.0)
    proc.create_time.return_value = 0.0
    proc.num_threads.return_value = 1
    proc.num_fds.return_value = 3
    proc.io_counters.return_value = SimpleNamespace(read_bytes=0, write_bytes=0)
    proc.rlimit.return_value = (1024, 1024)
    proc.memory_info.side_effect = lambda: SimpleNamespace(
        rss=sum(memory(minute)), text=4096
    )
    monkeypatch.setattr(psutil, "pids", lambda: [pid])
    monkeypatch.setattr(psutil, "Process", lambda pid: proc)
    sampler = ProcessSampler(resolve_proc=store.proc_id_for)
    ctx = RunContext(ProcdiagConfig(), proc_root=proc_root)
    for minute in range(MINUTES):
        monkeypatch.setattr("time.time", lambda: START + minute * 60)
        (proc_root / str(pid) / "status").write_text(status(*memory(minute)))
        for batch in sampler.collect(ctx):
            store.buffer(batch.table, batch.rows)
    monkeypatch.setattr("time.time", lambda: START + MINUTES * 60)
    store.flush()
    store.rollup_incremental()


def _leaks(store: Storage) -> list[float]:
    """The slope in MB/h of each MEM-LEAK-01 finding."""
    window = Window(START, START + MINUTES * 60)
    return [
        round(f.evidence["slope_mb_per_h"])
        for f in MemLeakRule().evaluate(store, window)
    ]


@pytest.fixture
def record(tmp_path, monkeypatch):
    with Storage(tmp_path / "leak.db") as store:

        def run(memory: Memory, **options) -> Storage:
            _record(store, monkeypatch, tmp_path / "proc", memory, **options)
            return store

        yield run


def test_reading_a_mapped_file_is_not_a_leak(record):
    store = record(lambda m: (3 * MiB, m * 2 * MiB, 0))

    assert _leaks(store) == []


def test_a_leak_counts_without_the_files_the_process_reads(record):
    store = record(lambda m: (m * MiB, m * 2 * MiB, 0))

    assert _leaks(store) == [60]


def test_growing_shared_memory_is_a_leak(record):
    """No other program can give it back, and it needs swap like the heap."""
    store = record(lambda m: (3 * MiB, 7 * MiB, m * MiB))

    assert _leaks(store) == [60]


def test_rss_is_judged_where_the_kernel_does_not_tell_files_apart(record):
    """Linux before 4.5 has no RssFile line."""
    store = record(lambda m: (m * MiB, 0, 0), status=lambda *_: "Name:\tworker\n")

    assert _leaks(store) == [60]


@pytest.mark.parametrize("groups", [337, 400])
def test_file_pages_are_read_for_a_user_in_hundreds_of_groups(record, groups):
    """The ``Groups`` line, which comes first, can fill several kilobytes.

    With 337 groups the first 4096 bytes end within the ``RssFile`` number.
    """

    def status(*memory: int) -> str:
        ids = " ".join(str(1_000_000_000 + n) for n in range(groups))
        # As many lines as Linux writes between the two.
        return f"Groups:\t{ids} \nVmPeak:\t{'0' * 300} kB\n" + _status(*memory)

    store = record(lambda m: (3 * MiB, m * 2 * MiB, 0), status=status)

    assert _leaks(store) == []
