"""Tier-2b process sampler: full-process-table scan with persistent PID cache.

This module implements the Tier-2b sampler described in design §4.4.  It
iterates over all running processes using psutil and emits one ``proc_samples``
row per process per tick.

Key design choices:

* **PID cache** — psutil Process objects are kept alive across ticks so that
  ``cpu_percent()`` can return a meaningful diff (the first call on a fresh
  object always returns 0.0 or None on some platforms).  A PID's first sample
  holds its CPU use since it started instead: a batch job that started since
  the previous scan is then a culprit of the spike it causes.  That value is
  None for a process younger than a second and when the boot time cannot be
  read.
* **oneshot context** — all attributes are read inside ``Process.oneshot()``
  to minimise /proc round-trips.
* **AccessDenied handling** — if I/O counters are denied, the ``io_read_delta``
  and ``io_write_delta`` columns are set to ``None`` and the instance-level
  counters ``io_denied`` / ``io_total`` are incremented.  T06 uses the ratio
  to report observation quality.
* **Child I/O** — when a process waits for a child that ended, Linux adds the
  child's counters to its own ``/proc/<pid>/io``.  What the scans already
  recorded for the child is taken off the parent again (``_finished_io``), so
  that a shell waiting for a backup is not listed as the one that wrote it.
  A process that started since the previous scan counts from 0, so the bytes
  of its first seconds stay with it.
* **PSS scrutiny mode** — if a process's ``proc_id`` is in ``pss_targets``
  (populated by T06 rules), the sampler additionally reads
  ``ctx.proc_root/<pid>/smaps_rollup`` and extracts the ``Pss:`` line.
* **File pages** — ``RssFile`` of ``/proc/<pid>/status``, which any user may
  read, is stored next to the RSS: pages of the files a process has mapped,
  which the kernel drops when it needs memory.  MEM-LEAK-01 leaves them out.
* **num_fds throttling** — ``num_fds()`` scans ``/proc/<pid>/fd`` and is the
  most expensive per-process call; it is sampled ~once per minute since
  FD-LEAK-01 only reads fds at 1-minute rollup granularity.
* **process counts** — each scan also emits one ``proc_counts`` row (processes
  scanned, zombies).  The state comes from ``/proc/<pid>/stat``, which
  ``cpu_percent()`` already parses inside ``oneshot()``, so it is free; it lets
  ZOMBIE-01 count real zombies instead of approximating them.  The row also
  holds the kernel's count of OOM kills (``/proc/vmstat``), with which
  OOM-KILL-01 tells a program that ended from one that was killed.
* **FD limits** — when a PID is first seen its RLIMIT_NOFILE is recorded on the
  identity (``record_fd_limits``), so FD-LEAK-01 extrapolates to the process's
  real limit rather than a guessed 1024/4096.

Process identity uses ``normalize_cmdline`` + ``resolve_proc`` (injected
callable) following the proc_registry contract from design §5.2.
"""

from __future__ import annotations

import time
from collections import defaultdict
from contextlib import suppress
from pathlib import Path
from typing import Callable, NamedTuple, Optional, Tuple

import psutil

from ..core.sampler import RunContext, SampleBatch, Sampler, register_sampler
from ..core.util import normalize_cmdline
from ..storage import make_row

# Per-attribute errors that degrade a single column to None instead of
# skipping the whole process.
_DENIED_OR_ZOMBIE = (psutil.AccessDenied, psutil.ZombieProcess)


class _Reading(NamedTuple):
    """Values read for one process inside a single ``oneshot()`` block."""

    cpu: Optional[float]
    rss: Optional[int]
    code_size: int  # of the program it runs, 0 = unknown
    num_threads: Optional[int]
    num_fds: Optional[int]
    io: Optional[Tuple[int, int]]  # cumulative (read_bytes, write_bytes)
    status: Optional[str]  # psutil.STATUS_* ("zombie", "running", ...)


class _Family(NamedTuple):
    """What ``/proc/<pid>/stat`` says of a process and its children."""

    parent: int
    faults: int  # minor page faults, its own and those of the children it waited for
    children_faults: int  # those of the children it waited for
    started: int = 0  # in ticks since boot, 0 = not read yet
    stack_start: int = 0  # 0 = hidden: another user's process


class _Image(NamedTuple):
    """What ``exec`` changes and a process that rewrites its own title does not.

    The name and the command line say nothing: both change either way.  Any user
    may read the code size, but it is the same for two scripts of one
    interpreter.  The start of the stack is random for each ``exec``, but hidden
    for another user's process.  0 = unknown.
    """

    code_size: int
    stack_start: int

    def replaced_by(self, now: _Image) -> bool:
        return any(a and b and a != b for a, b in zip(self, now))


class _Seen(NamedTuple):
    """The counters of a process at its last scan."""

    family: Optional[_Family]
    io: Optional[Tuple[int, int]]  # cumulative (read_bytes, write_bytes)


def _read_family(stat: str) -> Optional[_Family]:
    """Read a ``/proc/<pid>/stat``, which any user may, or None.

    Not ``psutil.Process.ppid()``: it looks for a reused PID each time, which
    made a scan a quarter longer.  A plain string, because a ``Path`` for each
    process costs more than the read.
    """
    with suppress(OSError, ValueError, IndexError):
        with open(stat, "rb", buffering=0) as f:
            # The name, in parentheses, may hold spaces and parentheses itself.
            fields = f.read(4096).rpartition(b")")[2].split(None, 26)
        children_faults = int(fields[8])
        return _Family(
            parent=int(fields[1]),
            faults=int(fields[7]) + children_faults,
            children_faults=children_faults,
            started=int(fields[19]),
            stack_start=int(fields[25]),
        )
    return None


def _oom_kills(proc_root: Path) -> Optional[int]:
    """How many processes the kernel killed for memory since boot, or None.

    Counts the kills of a cgroup at its limit too.  Any user may read it, unlike
    the kernel log.  Linux 4.13 added the line.
    """
    with suppress(OSError, ValueError):
        for line in (proc_root / "vmstat").read_bytes().splitlines():
            if line.startswith(b"oom_kill "):
                return int(line.split()[1])
    return None


def _read_pss_bytes(smaps_rollup: Path) -> Optional[int]:
    """Extract the ``Pss:`` total from ``smaps_rollup`` in bytes.

    Returns ``None`` if the file is absent or the line is not found.
    The file reports values in kB; this function converts to bytes.
    """
    try:
        text = smaps_rollup.read_text()
        for line in text.splitlines():
            if line.startswith("Pss:"):
                parts = line.split()
                # format: "Pss:  N kB"
                if len(parts) >= 2:
                    return int(parts[1]) * 1024
        return None
    except Exception:
        return None


def _read_rss_file(status: str) -> Optional[int]:
    """The ``RssFile`` of a ``/proc/<pid>/status`` in bytes, or None.

    Linux 4.5 added the line; a kernel worker has none.
    """
    with suppress(OSError, ValueError):
        with open(status, "rb", buffering=0) as f:
            _, found, rest = f.read().partition(b"\nRssFile:")
        if found:
            return int(rest.split(None, 1)[0]) * 1024
    return None


# The start time and the CPU time are both counted in ticks of 10 ms, so the
# share of a process younger than this is mostly rounding (over 100 % was seen).
_MIN_AGE_SEC = 1.0


def _cpu_since_start(
    proc: psutil.Process, boot_time: Optional[float]
) -> Optional[float]:
    """CPU % of *proc* since it started, as ``cpu_percent()`` would measure it.

    ``cpu_percent()`` measures since its previous call on the same object, so
    the first read of a PID has nothing to compare with.  The age comes from
    the boot clock: ``create_time()`` adds the boot time of ``/proc/stat``,
    which is cut to whole seconds, so on the wall clock a process one second
    old could look half as busy.  Without a boot time (a ``/proc/stat`` that
    has no ``btime`` line) there is no start time to measure from.
    """
    if boot_time is None:
        return None
    try:
        times = proc.cpu_times()
        started = proc.create_time() - boot_time
    except _DENIED_OR_ZOMBIE:
        return None
    age = time.clock_gettime(time.CLOCK_BOOTTIME) - started
    if age < _MIN_AGE_SEC:
        return None
    return round((times.user + times.system) / age * 100.0, 1)


@register_sampler
class ProcessSampler(Sampler):
    """Tier-2b: full-process-table scan with persistent PID-object cache.

    Emits rows into ``proc_samples``.  See module docstring for full design
    rationale.
    """

    name = "process"
    title = "プロセス走査 (Tier-2b)"
    tier = "T2b"
    interval_key = "process_interval"
    what = (
        "全プロセスを psutil で走査し、CPU・メモリ・FD数・I/O を記録する。"
        "PID キャッシュを保持して cpu_percent の差分を正確に計測する。"
    )
    why = (
        "cgroup 統計が『何が』資源を食っているかを示す際、"
        "プロセス粒度の犯人特定には個別プロセスの詳細計測が必要なため"
    )
    manual_commands = [
        "ps aux --sort=-%cpu | head -20",
        "top -b -n 1",
    ]

    def __init__(
        self,
        resolve_proc: Callable[[str, str, str, float], int],
        record_fd_limits: Optional[Callable[[int, int, int], None]] = None,
    ) -> None:
        # resolve_proc(name, hash12, cmdline_sample, ts) -> proc_id
        self._resolve_proc = resolve_proc
        # record_fd_limits(proc_id, soft, hard); None disables limit capture.
        self._record_fd_limits = record_fd_limits
        # proc_id -> the (soft, hard) FD limits recorded last.
        self._fd_limits: dict[int, tuple[int, int]] = {}
        # PID -> psutil.Process object cache.
        self._pid_cache: dict[int, psutil.Process] = {}
        # PID -> (proc_id, the program it runs).  The name and the command line
        # are read only when one of the two is new: every tick would cost ~1/3
        # of the scan (M8 measurement).
        self._identity: dict[int, tuple[int, _Image]] = {}
        # PIDs whose io_counters raised AccessDenied: privileges don't change
        # over a process lifetime, so skip the failing read (and its exception
        # cost — one per process per tick when running non-root) from then on.
        self._io_denied_pids: set[int] = set()
        # PID -> its counters at its previous scan.
        self._seen: dict[int, _Seen] = {}
        # The same of the processes that ended since then.
        self._ended: dict[int, _Seen] = {}
        # Observation quality counters.
        self.io_denied: int = 0
        self.io_total: int = 0
        # PSS scrutiny: set of proc_ids (max 5) for which smaps_rollup is read.
        self.pss_targets: set[int] = set()
        # Tick counter used to throttle the expensive num_fds() /proc/<pid>/fd
        # scan to roughly once per minute instead of every tick.
        self._tick: int = 0

    def setup(self, ctx: RunContext) -> None:
        """No capability detection needed for process scanning."""

    def collect(self, ctx: RunContext) -> list[SampleBatch]:
        """Scan all processes; return ``proc_samples`` rows + a ``proc_counts`` row."""
        ts = time.time()
        # Before any process is read: a kill counted here came before every
        # process this scan still finds alive.
        oom_kills = _oom_kills(ctx.proc_root)
        rows: list[tuple] = []
        zombies = 0
        read_fds = self._should_read_fds(ctx)
        boot_time: Optional[float]
        try:
            boot_time = psutil.boot_time()
        except (RuntimeError, OSError):
            boot_time = None
        self._refresh_pid_cache()
        ended = self._take_ended()
        proc_root = str(ctx.proc_root)

        for pid, proc in list(self._pid_cache.items()):
            identity = self._identity.get(pid)
            try:
                reading = self._read_process(
                    pid,
                    proc,
                    read_fds=read_fds,
                    first_read=identity is None,
                    boot_time=boot_time,
                )
                family = _read_family(f"{proc_root}/{pid}/stat")
                if self._pid_reused(pid, family):
                    # What was read is a difference from the process before it.
                    # The next scan finds this one as a new PID.
                    self._forget(pid)
                    continue
                image = _Image(reading.code_size, family.stack_start if family else 0)
                if identity is None or identity[1].replaced_by(image):
                    proc_id = self._register(pid, proc, image, ts, ctx)
                else:
                    proc_id = identity[0]
            except psutil.NoSuchProcess:
                # Process died between the pid listing and oneshot.
                self._forget(pid)
                continue
            except Exception:
                # AccessDenied (the process cannot be inspected at all) or any
                # other unexpected error — skip it for this tick.
                continue

            if reading.status == psutil.STATUS_ZOMBIE:
                zombies += 1

            io_read_delta, io_write_delta = self._io_deltas(
                pid, _Seen(family, reading.io), ended
            )

            # PSS scrutiny mode.
            pss: Optional[int] = None
            if proc_id in self.pss_targets:
                pss = _read_pss_bytes(ctx.proc_root / str(pid) / "smaps_rollup")

            status_file = f"{ctx.proc_root}/{pid}/status"
            rows.append(
                make_row(
                    "proc_samples",
                    ts=ts,
                    proc_id=proc_id,
                    pid=pid,
                    cpu_pct=reading.cpu,
                    rss=reading.rss,
                    rss_file=_read_rss_file(status_file) if reading.rss else None,
                    pss=pss,
                    num_threads=reading.num_threads,
                    num_fds=reading.num_fds,
                    io_read_delta=io_read_delta,
                    io_write_delta=io_write_delta,
                )
            )

        counts = make_row(
            "proc_counts",
            ts=ts,
            total=len(rows),
            zombies=zombies,
            oom_kills=oom_kills,
        )
        return [
            SampleBatch(table="proc_samples", rows=rows),
            SampleBatch(table="proc_counts", rows=[counts]),
        ]

    # ------------------------------------------------------------------
    # collect() steps
    # ------------------------------------------------------------------

    def _should_read_fds(self, ctx: RunContext) -> bool:
        """Whether this tick reads ``num_fds()`` (roughly once per minute).

        ``num_fds()`` opens and scans /proc/<pid>/fd for every process — the
        most expensive per-process syscall here.  FD-LEAK-01 reads fds at
        1-minute rollup granularity, so sampling it about once per minute
        (rather than every tick) is lossless for the rule while cutting the
        scan cost.
        """
        interval = max(ctx.config.sampling.process_interval, 1.0)
        fd_every = max(1, round(60.0 / interval))
        read_fds = self._tick % fd_every == 0
        self._tick += 1
        return read_fds

    def _refresh_pid_cache(self) -> None:
        """Add newly started PIDs to the cache and forget vanished ones."""
        try:
            live_pids = set(psutil.pids())
        except Exception:
            live_pids = set()

        first_scan = not self._pid_cache
        for pid in live_pids:
            if pid not in self._pid_cache:
                with suppress(psutil.NoSuchProcess, psutil.AccessDenied):
                    self._pid_cache[pid] = psutil.Process(pid)
                    if not first_scan:  # started since the previous one
                        self._seen[pid] = _Seen(_Family(0, 0, 0), (0, 0))

        for pid in list(self._pid_cache):
            if pid not in live_pids:
                self._forget(pid)

    def _pid_reused(self, pid: int, now: Optional[_Family]) -> bool:
        """Whether *pid* was given to another process since its last scan."""
        seen = self._seen.get(pid)
        before = seen.family.started if seen and seen.family else 0
        return now is not None and before not in (0, now.started)

    def _forget(self, pid: int) -> None:
        """Drop every per-PID cache entry for a process that is gone."""
        seen = self._seen.pop(pid, None)
        if seen is not None:
            self._ended[pid] = seen
        self._pid_cache.pop(pid, None)
        self._identity.pop(pid, None)
        self._io_denied_pids.discard(pid)

    def _read_process(
        self,
        pid: int,
        proc: psutil.Process,
        *,
        read_fds: bool,
        first_read: bool,
        boot_time: Optional[float],
    ) -> _Reading:
        """Read one process's metrics inside a single ``oneshot()`` block.

        Per-attribute AccessDenied / zombie errors degrade just that column to
        None; NoSuchProcess and a process-wide AccessDenied propagate to the
        caller.
        """
        with proc.oneshot():
            try:
                status: Optional[str] = proc.status()  # stat is cached in oneshot
            except _DENIED_OR_ZOMBIE:
                status = None
            cpu = proc.cpu_percent()  # on a first read: the next read's baseline
            if first_read:
                cpu = _cpu_since_start(proc, boot_time)
            rss: Optional[int] = None
            code_size = 0
            with suppress(*_DENIED_OR_ZOMBIE):
                memory = proc.memory_info()
                rss, code_size = memory.rss, memory.text
            try:
                num_threads: Optional[int] = proc.num_threads()
            except _DENIED_OR_ZOMBIE:
                num_threads = None
            num_fds: Optional[int] = None
            if read_fds:
                try:
                    num_fds = proc.num_fds()
                except (*_DENIED_OR_ZOMBIE, AttributeError):
                    num_fds = None
            io = self._read_io(pid, proc)
        return _Reading(cpu, rss, code_size, num_threads, num_fds, io, status)

    def _read_io(self, pid: int, proc: psutil.Process) -> Optional[Tuple[int, int]]:
        """Return cumulative ``(read_bytes, write_bytes)``, or None if unreadable.

        AccessDenied is expected for processes owned by other users when
        running non-root.  A once-denied PID stays denied, so the read (and its
        exception cost — one per process per tick) is skipped from then on;
        the missing-rate counters still tick for the quality report.
        """
        self.io_total += 1
        if pid in self._io_denied_pids:
            self.io_denied += 1
            return None
        try:
            io = proc.io_counters()
            return io.read_bytes, io.write_bytes
        except (psutil.AccessDenied, AttributeError):
            self.io_denied += 1
            self._io_denied_pids.add(pid)
            return None
        except (psutil.NoSuchProcess, psutil.ZombieProcess):
            return None

    def _register(
        self,
        pid: int,
        proc: psutil.Process,
        image: _Image,
        ts: float,
        ctx: RunContext,
    ) -> int:
        """Resolve and cache the ``proc_id`` of a PID that is new or ran ``exec``.

        *image* was read before the name and the command line: an ``exec`` in
        between is then seen by the next scan.
        """
        name = proc.name()
        try:
            cmdline = proc.cmdline()
        except _DENIED_OR_ZOMBIE:
            cmdline = []
        hash12, sample = normalize_cmdline(
            cmdline, replace_digits=ctx.config.sampling.cmdline_normalize
        )
        proc_id = self._resolve_proc(name, hash12, sample, ts)
        self._identity[pid] = (proc_id, image)
        self._capture_fd_limits(proc_id, proc)
        return proc_id

    def _capture_fd_limits(self, proc_id: int, proc: psutil.Process) -> None:
        """Record the RLIMIT_NOFILE of a new PID on its identity (best effort).

        Every PID is read once, because a restart may bring another limit; only
        a change is written.  Reading another user's limits needs root, so
        failures are expected when recording non-root.
        """
        if self._record_fd_limits is None:
            return
        try:
            soft, hard = proc.rlimit(psutil.RLIMIT_NOFILE)
        except Exception:  # AccessDenied / NoSuchProcess / platform without rlimit
            return
        limits = (int(soft), int(hard))
        if self._fd_limits.get(proc_id) != limits:
            self._record_fd_limits(proc_id, *limits)
            self._fd_limits[proc_id] = limits

    def _take_ended(self) -> dict[int, list[tuple[int, _Seen]]]:
        """The processes that ended since the last scan, by the PID of their parent."""
        ended: dict[int, list[tuple[int, _Seen]]] = defaultdict(list)
        for pid, seen in self._ended.items():
            if seen.family is not None:
                ended[seen.family.parent].append((pid, seen))
        self._ended = {}
        return ended

    def _io_deltas(
        self, pid: int, now: _Seen, ended: dict[int, list[tuple[int, _Seen]]]
    ) -> Tuple[Optional[int], Optional[int]]:
        """The bytes *pid* read and wrote itself since its previous scan.

        The kernel adds the I/O of a child to its parent's when the parent waits
        for it, and the child's page faults at the same moment.  So the counters
        each child in *ended* had at its last scan are taken off where the
        parent's grew by at least as much in every one of them: a parent that
        ignores SIGCHLD takes over nothing, and an orphan goes to init and not
        to its grandparent.  What a child did after its last scan is in the
        parent only, and stays there.

        ``(None, None)`` when the counters cannot be read, and on the first scan
        of a process that was there before the recording.
        """
        before = self._seen.get(pid)
        io = now.io or (before.io if before else None)
        self._seen[pid] = _Seen(now.family, io)
        if now.io is None or before is None or before.io is None:
            return None, None
        read = max(0, now.io[0] - before.io[0])
        written = max(0, now.io[1] - before.io[1])
        if now.family is None or before.family is None:
            return read, written
        faults = now.family.children_faults - before.family.children_faults
        children = list(ended.get(pid, ()))
        while children:
            child, seen = children.pop()
            child_read, child_written = seen.io or (0, 0)
            child_faults = seen.family.faults if seen.family else 0
            if (
                child_faults <= faults
                and child_read <= read
                and child_written <= written
            ):
                faults -= child_faults
                read -= child_read
                written -= child_written
                children += ended.get(child, ())
        return read, written
