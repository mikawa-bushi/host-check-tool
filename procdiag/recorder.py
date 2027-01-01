"""Always-on record loop: the resident daemon that wires all samplers together.

Maps to netdiag's ``watch.py`` (Watcher) — "light periodic loop that
escalates to full diagnosis on events" — but generalised to three tiers plus
disk, a spike trigger, a self-throttle meter, and a 60-second flush cadence.

Key design decisions (mirroring netdiag/Watcher):
- All components are injected via ``__init__`` so the recorder is testable
  without importing the real sampler modules (T02–T04 run in parallel).
- Signal handlers (SIGTERM/SIGINT/SIGHUP) are registered only when running
  in the main thread, and ``run()`` puts the previous handlers back before it
  returns; calling ``run()`` from a worker thread is safe but no signal
  handling occurs.  A SIGHUP that ``nohup`` set to be ignored stays ignored.
- ``run()`` can be called once per Recorder, like ``threading.Thread.start``.
- Watch-dir walks and the reads of the service and kernel-log samplers (which
  wait on systemctl / journalctl) run on their own threads (see
  ``_job_dir_scan`` and ``_job_event_read``).
- The scheduler uses ``time.monotonic`` as its clock so suspend/resume gaps
  are visible in ops_events without distorting wall-clock timestamps.
- A single ``threading.Event`` (``_stop``) coordinates graceful shutdown
  across the scheduler, the signal handler, and ``duration``-based expiry.
"""

from __future__ import annotations

import copy
import fcntl
import logging
import os
import platform
import signal
import socket
import sqlite3
import threading
import time
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, Optional

from . import service, spikes
from .config import ProcdiagConfig
from .core import util
from .core.result import Capability
from .core.sampler import Note, RunContext, SampleBatch, Sampler
from .core.util import MiB
from .scheduler import TierScheduler
from .storage import TABLE_COLUMNS, FileLoss, Storage

try:
    from . import __version__ as _VERSION
except ImportError:
    _VERSION = "unknown"

logger = logging.getLogger(__name__)

# Samplers that record what happened since their previous read (up to one
# 5-minute interval ago): stopping reads them once more to keep that tail.  They
# wait on systemctl / journalctl, which can hang for the 10 seconds of their
# timeout, so each read runs on its own thread (see ``_job_event_read``).
_EVENT_SAMPLERS = ("service", "kernel_log")
# How long the job that starts such a read waits for it.  A read that ends this
# soon is kept in the same tick; a slower one no longer holds the 1 s sampling.
_EVENT_READ_WAIT_SEC = 0.1

# How long the dir job waits for the walk it started.  A walk that ends this
# soon (a small or missing directory) is kept in the same tick, as when walks
# ran on the scheduler thread; a longer one no longer holds the 1 s sampling.
_DIR_WALK_WAIT_SEC = 0.1
# How long a walk may run past its whole time budget before it counts as stuck.
_WALK_STUCK_SLACK_SEC = 30.0

# What the stop waits for what still runs, at most, in all: the reads of the
# event samplers (the ones running and the last ones it starts) and a watch-dir
# walk.  A hung journalctl and a hung systemctl each hold their 10 s timeout, and
# a walk stuck on a mount holds its whole time budget; after the service's
# TimeoutStopSec systemd kills the recorder with its session open.  Everything
# recorded is written before the wait, so only what is not finished is lost.
_STOP_WAIT_MAX_SEC = service.TIMEOUT_STOP_SEC / 3

_LOSS_MESSAGES = {
    FileLoss.MOVED: (
        "記録中に、記録 DB のファイルが別の名前に移されました (%s)。記録を止めます。"
        "ここまでの記録は、移した先のファイルに入ります"
    ),
    FileLoss.DELETED: (
        "記録中に、記録 DB のファイルが消されたか、別のディスクへ移されたか、"
        "別のファイルに置き換えられました (%s)。"
        "このまま続けても記録が残らないので、記録を止めます"
    ),
    FileLoss.EMPTIED: (
        "記録中に、記録 DB のファイルの中身が空にされました (%s)。"
        "それまでの記録は失われ、このまま続けても読める DB にならないので、記録を止めます。"
        "このファイルを消してから記録し直してください"
    ),
}

# A change of the kernel's boot time that counts as the wall clock being set (it
# has a resolution of 1 s, and small corrections do not matter to the sessions).
_CLOCK_STEP_SEC = 5.0


def _read_boot_time() -> float:
    """The boot time by the wall clock as it is now, 0.0 when unreadable."""
    import psutil

    try:
        return psutil.boot_time()
    except Exception:
        return 0.0


def _read_suspended() -> float:
    """Seconds this boot has spent suspended: the monotonic clock leaves them out."""
    return time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()


class _AlreadyRecording(Exception):
    """Another recorder writes to the same DB."""


def _lock_recording(db_path: Path) -> Optional[int]:
    """Hold ``<db>.lock`` for this recording; the fd to close at its end.

    The kernel drops the lock with the process, also on ``kill -9``.  Not the DB
    file itself: closing another fd of it would drop SQLite's own locks.  ``None``
    when the folder or filesystem cannot lock: recording matters more.
    """
    try:
        lock = f"{os.path.realpath(db_path)}.lock"  # one file for every spelling
        fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        raise _AlreadyRecording from None
    except OSError:
        os.close(fd)
        return None
    return fd


class Recorder:
    """Resident record loop for procdiag.

    All collaborators are injection points so unit tests can supply fakes
    without importing the real sampler implementations.

    Parameters
    ----------
    config:
        Validated ``ProcdiagConfig``; drives all intervals and thresholds.
    db_path:
        Override for ``config.db_path`` (convenient in tests).
    duration:
        If given, ``run()`` exits after this many seconds (monotonic).
        ``None`` means run forever (until a signal).
    ctx:
        Pre-built ``RunContext``; created from *config* if ``None``.
    samplers:
        Dict mapping keys ``"system"``, ``"cgroup"``, ``"process"``,
        ``"disk"`` to ``Sampler`` instances.  If ``None`` the real
        implementations are imported lazily (T09 wiring).
    trigger:
        Spike-trigger object; must implement
        ``observe(snap, mono_now) -> SpikeDecision | None``.
    selfmeter:
        Self-overhead meter; must implement
        ``sample() -> (float, int)``,
        ``update(mono_now) -> str | None``, and expose ``factor: float``.
    storage:
        Pre-built ``Storage`` instance (useful in tests).
    clock:
        Monotonic clock callable (injectable for tests).
    sleep:
        Sleep callable (injectable for tests).
    on_start:
        Called once the DB took the session's meta and the samplers are set
        up, just before the first tick; not called when the recording cannot
        start.
    """

    def __init__(
        self,
        config: ProcdiagConfig,
        *,
        db_path: Optional[Path] = None,
        duration: Optional[float] = None,
        ctx: Optional[RunContext] = None,
        samplers: Optional[Dict[str, Sampler]] = None,
        trigger: Any = None,
        selfmeter: Any = None,
        storage: Optional[Storage] = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        on_start: Optional[Callable[[], None]] = None,
    ) -> None:
        self._config = config
        self._on_start = on_start
        self._duration = duration
        self._clock = clock
        self._sleep = sleep
        self._stop = threading.Event()

        # Storage -----------------------------------------------------------
        if storage is not None:
            self._storage = storage
            self._owns_storage = False
        else:
            path = Path(db_path) if db_path is not None else Path(config.db_path)
            self._storage = Storage(path)
            self._owns_storage = True

        # RunContext --------------------------------------------------------
        self._ctx = ctx if ctx is not None else RunContext(config)

        # Samplers (lazy import if not injected) ----------------------------
        if samplers is not None:
            self._samplers = samplers
        else:
            # T09 wiring: build real sampler instances with storage callbacks.
            self._samplers = self._build_samplers()

        # Collaborators (build defaults when not injected) ------------------
        # The default trigger is built in run(), once setup() has found out
        # whether PSI can be read.
        self._trigger = trigger

        if selfmeter is not None:
            self._selfmeter = selfmeter
        else:
            self._selfmeter = self._build_selfmeter()

        # Internal state ----------------------------------------------------
        self._start_mono: float = 0.0
        self._last_retention_mono: float = 0.0
        # Whether a retention of this run went by a clock known to be right.
        self._retention_by_clock = False
        self._boot_time: float = 0.0
        self._suspended: float = 0.0
        # sessions row of this run (None when it could not be opened).
        self._session_id: Optional[int] = None
        self._flush_interval = 60.0
        self._retention_interval = 3600.0
        # Keys of the notes and capabilities this session has already kept.
        self._noted: set[str] = set()
        # Capability -> id of the ``unobserved`` event kept for it (None: not written).
        self._unobserved_kept: dict[Capability, Optional[int]] = {}
        self._ran = False
        self._file_loss: Optional[FileLoss] = None
        self._dir_walk: Optional[_DirWalk] = None
        # The reads of the event samplers that are running, by sampler name.
        self._event_reads: dict[str, _EventRead] = {}

    # ------------------------------------------------------------------
    # Sampler / collaborator factory (T09 wiring)
    # ------------------------------------------------------------------

    def _build_samplers(self) -> Dict[str, Sampler]:
        """Import real sampler classes and wire storage callbacks.

        ``CgroupSampler`` and ``ProcessSampler`` require registry-id callbacks
        bound to the live Storage instance so they can resolve unit/process IDs
        without holding a reference to the storage object themselves.
        """
        from .samplers.cgroup import CgroupSampler  # type: ignore[import]
        from .samplers.disk import DiskSampler  # type: ignore[import]
        from .samplers.kernel_log import (  # type: ignore[import]
            CURSOR_KEY,
            KernelLogSampler,
        )
        from .samplers.process import ProcessSampler  # type: ignore[import]
        from .samplers.service import ServiceSampler  # type: ignore[import]
        from .samplers.system import SystemSampler  # type: ignore[import]
        from .samplers.thermal import ThermalSampler  # type: ignore[import]

        return {
            "system": SystemSampler(),
            "cgroup": CgroupSampler(resolve_cg=self._storage.cg_id_for),
            "process": ProcessSampler(
                resolve_proc=self._storage.proc_id_for,
                record_fd_limits=self._storage.set_proc_fd_limits,
            ),
            "disk": DiskSampler(),
            "thermal": ThermalSampler(),
            "service": ServiceSampler(),
            "kernel_log": KernelLogSampler(cursor=self._storage.meta().get(CURSOR_KEY)),
        }

    def _build_trigger(self) -> Any:
        """Build a SpikeTrigger in PSI mode only when setup() could read PSI.

        On a kernel with PSI disabled ``/proc/pressure`` exists but cannot be
        read; the trigger then needs the CPU / memory / swap fallback.
        """
        try:
            from .samplers.trigger import SpikeTrigger  # type: ignore[import]

            psi_available = self._ctx.capabilities.get(Capability.PSI.value, False)
            return SpikeTrigger(self._config.trigger, psi_available=psi_available)
        except Exception:
            logger.warning(
                "SpikeTrigger の初期化に失敗しました — トリガなしで継続します"
            )
            return None

    def _build_selfmeter(self) -> Any:
        """Build a SelfMeter from the budget config."""
        try:
            from .samplers.selfmeter import SelfMeter  # type: ignore[import]

            return SelfMeter(
                self._config.budget,
                process_interval=self._config.sampling.process_interval,
            )
        except Exception:
            logger.warning(
                "SelfMeter の初期化に失敗しました — 自己計測なしで継続します"
            )
            return None

    # ------------------------------------------------------------------
    # Meta helpers
    # ------------------------------------------------------------------

    def _write_meta(self) -> None:
        """Record session-start metadata into the meta table."""
        import psutil

        boot_time = self._boot_time = _read_boot_time()

        self._storage.write_meta(
            {
                "hostname": socket.gethostname(),
                "kernel": platform.release(),
                "cpu_count": str(psutil.cpu_count() or ""),
                "boot_time": str(boot_time),
                "procdiag_version": _VERSION,
                "config": self._config.to_json(),
                "started_ts": str(time.time()),
            }
        )

    # ------------------------------------------------------------------
    # Sampling helpers
    # ------------------------------------------------------------------

    def _run_sampler(self, name: str) -> list[SampleBatch]:
        """Run the named sampler (when configured) and buffer its batches.

        Returns the batches so callers (the spike handler) can also inspect the
        rows they just recorded.  ``Sampler.run`` never raises.
        """
        sampler = self._samplers.get(name)
        if sampler is None:
            return []
        batches = sampler.run(self._ctx)
        for batch in batches:
            self._storage.buffer(batch.table, batch.rows)
        if self._ctx.notes:
            self._keep_failure_notes(name)
        if self._ctx.unobserved.keys() != self._unobserved_kept.keys():
            self._keep_unobserved()
        return batches

    def _keep_failure_notes(self, sampler: str) -> None:
        """Keep the first note of each key of this session in the DB.

        The notes are the samplers' collect failures and the watch dirs they
        cannot read.  Once per key: a sampler that fails on every tick must not
        fill the DB with the same note.  ``check`` shows them in its quality
        notes.  A plain string (what a custom sampler appended before notes had
        keys) is keyed by *sampler*, the one that was running: its text may
        change on every tick.
        """
        notes, self._ctx.notes = self._ctx.notes, []
        for note in notes:
            if isinstance(note, str):
                note = Note(sampler, note)
            if note.key in self._noted:
                continue
            self._noted.add(note.key)
            self._record_event("sampler_failed", note.text)

    def _keep_unobserved(self) -> None:
        """Keep in the DB what this session cannot observe, once per capability.

        What a session cannot observe goes with its data, so ``check`` does
        not read the rules that needed it as "no problem".  A sampler that
        starts to fail for good mid-session adds to it too, and one that read
        after all (``RunContext.observed``) takes it back: what it recorded must
        not be hidden by what the failed reads said.
        """
        for capability, reason in self._ctx.unobserved.items():
            if capability in self._unobserved_kept:
                continue
            self._unobserved_kept[capability] = None
            try:
                self._unobserved_kept[capability] = self._storage.record_unobserved(
                    capability, reason
                )
            except sqlite3.Error as exc:
                logger.error("観測できない項目を記録 DB に書き込めません: %s", exc)
        for capability in [
            c for c in self._unobserved_kept if c not in self._ctx.unobserved
        ]:
            event_id = self._unobserved_kept.pop(capability)
            if event_id is None:
                continue
            try:
                self._storage.forget_unobserved(event_id)
            except sqlite3.Error as exc:
                logger.error("観測できた項目を記録 DB に反映できません: %s", exc)

    # ------------------------------------------------------------------
    # Spike handling
    # ------------------------------------------------------------------

    def _handle_spike(self, decision: Any, snap: Any) -> None:
        """Run T2a+T2b immediately and record a spike_events row.

        The spike_events row is self-contained: top_processes / top_cgroups
        carry the culprit snapshot inline, so committing it atomically is
        sufficient — a power cut can never leave a spike_events row that
        "references" missing data.  The freshly buffered cg/proc samples are
        persisted by the next interval flush; we deliberately do *not* force an
        extra fsync here, since this runs on the 1-second T1 thread precisely
        when the host is already under pressure (WAL + synchronous=NORMAL makes
        the deferred flush equally durable).
        """
        cg_batches = self._run_sampler("cgroup")
        proc_batches = self._run_sampler("process")

        self._storage.record_spike(
            trigger_type=getattr(decision, "trigger_type", "unknown"),
            psi_snapshot=spikes.encode_psi_snapshot(
                getattr(decision, "psi_snapshot", None)
            ),
            top_processes=spikes.encode_top_processes(
                _records(proc_batches, "proc_samples")
            ),
            top_cgroups=spikes.encode_top_cgroups(_records(cg_batches, "cg_samples")),
        )

    # ------------------------------------------------------------------
    # Scheduled job callables
    # ------------------------------------------------------------------

    def _check_db_file(self) -> None:
        """Stop when the DB file is gone: every further row would be lost unseen."""
        if self._file_loss is None:
            self._file_loss = self._storage.file_loss()
            if self._file_loss is not None:
                logger.error(_LOSS_MESSAGES[self._file_loss], self._storage.path)
                self._stop.set()

    def _check_suspend(self) -> None:
        """Record a gap event for a suspend: no job is late by its own clock."""
        suspended = _read_suspended()
        delay, self._suspended = suspended - self._suspended, suspended
        if delay > 3.0 * self._config.sampling.system_interval:
            self._record_event("gap", f"{delay:.1f}s スリープ")

    def _job_system(self) -> None:
        """Tier-1 job: sample system, check trigger, update selfmeter."""
        self._check_db_file()
        self._check_suspend()
        self._take_dir_walk()
        self._take_event_reads()
        sampler = self._samplers.get("system")
        if sampler is None:
            return

        self._run_sampler("system")

        # Retrieve the snapshot that T1 deposits on the sampler.
        snap = getattr(sampler, "last_snapshot", None)

        # Spike-trigger check.
        if snap is not None and self._trigger is not None:
            decision = self._trigger.observe(snap, self._clock())
            if decision is not None:
                try:
                    self._handle_spike(decision, snap)
                except sqlite3.Error as exc:
                    self._say_kept(exc)
                except Exception:
                    logger.exception("スパイク処理例外")

        # Selfmeter update.
        if self._selfmeter is not None:
            throttle_result = self._selfmeter.update(self._clock())
            if throttle_result is not None:
                self._record_event(throttle_result, "selfmeter自動減速")

    def _job_dir_scan(self) -> None:
        """Tier-3 dir job: start a watch-dir walk unless one is still running.

        A walk may use its whole time budget per directory (10 s by default);
        on the scheduler thread it would stop the 1 s system sampling and the
        spike trigger for that long, and the stall would be recorded as a gap.
        """
        sampler = self._samplers.get("disk")
        if sampler is None or not hasattr(sampler, "collect_dirs"):
            return
        self._take_dir_walk()
        if self._dir_walk is None:
            self._dir_walk = _DirWalk(sampler, self._ctx)
            self._dir_walk.join(_DIR_WALK_WAIT_SEC)
            self._take_dir_walk()

    def _job_event_read(self, name: str) -> None:
        """Start the read of an event sampler on its own thread.

        A read of ``journalctl`` or ``systemctl`` may use its whole timeout; on
        the scheduler thread it would stop the 1 s system sampling and the spike
        trigger for that long, and the hole would be recorded as a gap.  A read
        is not started while the last one still runs.
        """
        self._take_event_read(name)
        sampler = self._samplers.get(name)
        if sampler is None or name in self._event_reads:
            return
        read = self._event_reads[name] = _EventRead(sampler, self._ctx)
        read.join(_EVENT_READ_WAIT_SEC)
        self._take_event_read(name)

    def _take_event_reads(self) -> None:
        for name in list(self._event_reads):
            self._take_event_read(name)

    def _take_event_read(self, name: str) -> bool:
        """Keep what a finished read recorded, on the scheduler thread.

        The read worked on its own copy of the context; what it noted and what
        it could not observe (or observed after all) of the sampler's own
        capability are taken over here.  Returns whether the read was done.
        """
        read = self._event_reads.get(name)
        if read is None or read.running():
            return False
        del self._event_reads[name]
        for batch in read.batches:
            self._storage.buffer(batch.table, batch.rows)
        capability = getattr(read.sampler, "capability", None)
        if capability is not None:
            reason = read.ctx.unobserved.get(capability)
            if reason is None:
                self._ctx.unobserved.pop(capability, None)
            else:
                self._ctx.unobserved[capability] = reason
            if capability.value in read.ctx.capabilities:
                self._ctx.capabilities[capability.value] = read.ctx.capabilities[
                    capability.value
                ]
        if read.ctx.notes:
            self._ctx.notes.extend(read.ctx.notes)
            self._keep_failure_notes(name)
        if self._ctx.unobserved.keys() != self._unobserved_kept.keys():
            self._keep_unobserved()
        return True

    def _final_event_reads(self, deadline: float) -> None:
        """At stop, read the event samplers once more to keep what they have not read yet.

        A read that is still running began before the last lines were logged:
        when it ends by *deadline* it is kept and one more follows.  One that
        does not end waits on the same hung command a new read would, so none is
        started.  The samplers are read at once; whatever is not done by
        *deadline* is left out and noted.
        """
        names = [name for name in _EVENT_SAMPLERS if name in self._samplers]
        running = [name for name in names if name in self._event_reads]
        pending = [name for name in names if name not in running]
        for name in pending:
            self._event_reads[name] = _EventRead(self._samplers[name], self._ctx)
        for name in running:
            if self._wait_for_read(name, deadline):
                self._event_reads[name] = _EventRead(self._samplers[name], self._ctx)
                pending.append(name)
        for name in pending:
            self._wait_for_read(name, deadline)

    def _wait_for_read(self, name: str, deadline: float) -> bool:
        """Keep the read of *name* once it is done, waiting until *deadline* at most.

        Notes the read that is not done by then (it stays running); returns
        whether it was done.
        """
        self._event_reads[name].join(max(0.0, deadline - time.monotonic()))
        if self._take_event_read(name):
            return True
        self._ctx.notes.append(
            Note(
                f"{name}_stop",
                f"{name}: 停止時に読み取りが終わらなかったため、最後の読み取りは"
                "記録していません (journalctl / systemctl が応答していない可能性)",
            )
        )
        self._keep_failure_notes(name)
        return False

    def _take_dir_walk(self) -> None:
        """Buffer the rows and notes of a finished walk, on the scheduler thread."""
        walk = self._dir_walk
        if walk is None:
            return
        if walk.running():
            self._note_stuck_walk(walk)
            return
        self._dir_walk = None
        for batch in walk.batches:
            self._storage.buffer(batch.table, batch.rows)
        if walk.ctx.notes:
            self._ctx.notes.extend(walk.ctx.notes)
            self._keep_failure_notes("disk")

    def _wait_for_dir_walk(self, deadline: float) -> None:
        """Keep a walk that is still running once it is done, waiting until *deadline* at most.

        A walk that is not done by then is left out and noted.
        """
        walk = self._dir_walk
        if walk is None:
            return
        walk.join(max(0.0, min(walk.budget, deadline - time.monotonic())))
        self._take_dir_walk()
        if self._dir_walk is not None:
            self._ctx.notes.append(
                Note(
                    "dir_walk_stop",
                    "disk_dirs: 停止時に監視ディレクトリの走査が終わらなかったため、"
                    "その結果は記録していません "
                    "(マウント先が応答していない可能性)",
                )
            )
            self._keep_failure_notes("disk")

    def _note_stuck_walk(self, walk: "_DirWalk") -> None:
        """Say once that a walk outlived its whole time budget by far.

        Nothing else tells why ``dir_samples`` stops: a walk that never ends
        keeps the next one from starting.
        """
        if "dir_walk" in self._noted:
            return
        if walk.age() <= walk.budget + _WALK_STUCK_SLACK_SEC:
            return
        self._ctx.notes.append(
            Note(
                "dir_walk",
                f"disk_dirs: 監視ディレクトリの走査が時間予算 ({walk.budget:g} 秒) を"
                "過ぎても終わりません (マウント先が応答していない可能性)。"
                "終わるまで dir_samples を記録できません",
            )
        )
        self._keep_failure_notes("disk")

    def _say_kept(self, exc: sqlite3.Error) -> None:
        """Say why the DB cannot be written; what was to be written is kept."""
        logger.error(
            "記録 DB に書き込めません (%s): %s。書けるようになるまで記録をメモリに残します",
            self._storage.path,
            exc,
        )

    def _record_event(self, kind: str, detail: str) -> None:
        """Record an ops_event; one the DB does not take goes in with a later flush."""
        try:
            self._storage.record_event(kind, detail)
        except sqlite3.Error as exc:
            self._say_kept(exc)

    def _flush(self, reason: str) -> bool:
        """Write the buffered rows; on failure say why and keep them buffered."""
        try:
            self._storage.flush(reason=reason)
        except sqlite3.Error as exc:
            self._say_kept(exc)
            return False
        except Exception:
            # Not SQLite's: still no reason to end the session unclosed.
            logger.exception(
                "記録 DB への書き込みで想定外の例外 (%s)", self._storage.path
            )
            return False
        # Those the DB did not take are told again by the next sampler run.
        self._unobserved_kept = {
            capability: event_id
            for capability, event_id in self._unobserved_kept.items()
            if event_id is not None
        }
        return True

    @contextmanager
    def _upkeep(self, what: str) -> Iterator[None]:
        """Keep recording when *what* fails; a later run catches up on it."""
        try:
            yield
        except sqlite3.Error as exc:
            logger.error(
                "%sができませんでした (記録 DB: %s): %s", what, self._storage.path, exc
            )
        except Exception:
            logger.exception("%sで想定外の例外", what)

    def _follow_clock(self, session_id: int) -> None:
        """Correct the session's start when the wall clock was set since.

        The kernel's boot time moves with the wall clock and not with a suspend,
        so its change is the step: a host whose clock is wrong at boot (an RTC
        in local time or without a battery) gets its real start back.
        """
        boot_time = _read_boot_time()
        step = boot_time - self._boot_time
        if boot_time and self._boot_time and abs(step) >= _CLOCK_STEP_SEC:
            self._storage.shift_session(session_id, step, boot_time)
            self._boot_time = boot_time

    def _job_flush(self) -> None:
        """Flush buffer, run incremental rollup, and (hourly) retention.

        After a failed flush, rollup waits for the rows still buffered (rolling
        up now would move its watermark past minutes not yet in the DB), but
        retention and the size guard still run: freeing space is what lets the
        next flush succeed.
        """
        if self._flush("interval"):
            with self._upkeep("1 分集計"):
                self._storage.rollup_incremental()
            if self._session_id is not None:
                # Heartbeat: after a power cut this is when the host went down.
                with self._upkeep("セッションの生存記録"):
                    self._follow_clock(self._session_id)
                    self._storage.touch_session(self._session_id)

        now_mono = self._clock()
        # The first run is before NTP has answered: one more follows once it has,
        # or a PC used for less than an hour a day would never prune by the clock.
        synchronized = util.clock_synchronized()
        if now_mono - self._last_retention_mono >= self._retention_interval or (
            synchronized and not self._retention_by_clock
        ):
            self._last_retention_mono = now_mono
            self._retention_by_clock = synchronized
            with self._upkeep("保持期間を過ぎた記録の削除"):
                self._storage.retention(
                    self._config.retention.raw,
                    self._config.retention.rollup,
                )

            # DB size guard — run immediately after retention so freed pages
            # are already gone before we compute the size.
            with self._upkeep("DB サイズの確認"):
                ret = self._config.retention
                self._storage.enforce_size_budget(
                    max_bytes=(
                        int(ret.db_max_size_mb * MiB)
                        if ret.db_max_size_mb is not None
                        else None
                    ),
                    min_free_bytes=int(ret.min_free_disk_mb * MiB),
                )

    def _job_pss_precheck(self) -> None:
        """PSS pre-check job: update pss_targets on the process sampler.

        Reads the recent proc_rollup_1m window and lets
        :func:`~procdiag.diagnosis.memory.select_pss_targets` pick the
        fastest-growing RSS series; the result becomes the process sampler's
        pss_targets.  A changed target set is logged as a ``pss_scrutiny``
        event.  Uses hasattr to remain a no-op when the injected sampler does
        not expose pss_targets (e.g. fake samplers in test_recorder.py).
        """
        from .diagnosis.memory import (  # local import: keeps startup light
            PSS_PRECHECK_WINDOW_HOURS,
            select_pss_targets,
        )

        sampler = self._samplers.get("process")
        if sampler is None or not hasattr(sampler, "pss_targets"):
            return

        now = time.time()
        try:
            processes = self._storage.proc_rollup_columns(
                now - PSS_PRECHECK_WINDOW_HOURS * 3600.0, now
            )
        except Exception:
            logger.exception("PSS事前チェック: proc_rollup_1m 読み取り例外")
            return

        ranked = select_pss_targets(processes)
        new_targets = set(ranked)
        if new_targets != set(sampler.pss_targets):
            labels = [f"proc_id={pid} name={self._proc_label(pid)}" for pid in ranked]
            self._record_event(
                "pss_scrutiny", "; ".join(labels) if labels else "(なし)"
            )

        sampler.pss_targets = new_targets

    def _proc_label(self, proc_id: int) -> str:
        """Registered process name for an ops_events label (never raises)."""
        try:
            return self._storage.proc_name(proc_id)
        except Exception:
            return f"proc_{proc_id}"

    def _on_gap(self, delay: float, job_name: str) -> None:
        """Record a gap event when a job fires more than 3× its interval late."""
        # The leading "<delay>s" token is parsed back by
        # engine._parse_gap_delay_seconds to compute ObservationQuality.gap_seconds.
        detail = f"{delay:.1f}s ジョブ{job_name}"
        self._record_event("gap", detail)

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    def run(self) -> int:
        """Run the record loop.

        Returns 0 on normal exit, 1 when another recorder writes to the DB, when
        it cannot be written at start, when its file is deleted, moved, replaced
        or emptied on the way or when the rows buffered at stop could not be
        written.  Raises RuntimeError when called a second time: the first run
        ended its session and closed the DB it opened.
        """
        if self._ran:
            raise RuntimeError(
                "Recorder.run() は 1 つの Recorder で 1 回だけ呼べます。"
                "もう一度記録するときは Recorder を作り直してください"
            )
        self._ran = True
        try:
            lock = _lock_recording(self._storage.path)
        except _AlreadyRecording:
            logger.error(
                "この DB には別の procdiag が記録中のため、記録を始めません (%s)。"
                "2 つで記録すると値が二重に数えられます。別の DB に記録するには --db を"
                "指定してください",
                self._storage.path,
            )
            if self._owns_storage:
                self._storage.close()
            return 1
        # Before the session opens: a stop while the samplers are set up must
        # close it too, or the next boot reads it as a power cut.
        previous_handlers = self._register_signals()
        try:
            return self._run()
        finally:
            # A caller that keeps running (procdiag quick diagnoses next) must get
            # Ctrl-C back as KeyboardInterrupt instead of a no-op stop request.
            for signum, handler in previous_handlers.items():
                signal.signal(signum, handler)
            if lock is not None:
                os.close(lock)

    def _run(self) -> int:
        self._start_mono = self._clock()
        self._suspended = _read_suspended()
        # Due at the first flush: recordings shorter than the interval (a PC used
        # for an hour at a time) would otherwise never prune.
        self._last_retention_mono = float("-inf")

        try:
            self._write_meta()
        except sqlite3.Error as exc:
            logger.error(
                "記録 DB に書き込めないため、記録を始められません (%s): %s",
                self._storage.path,
                exc,
            )
            if self._owns_storage:
                self._storage.close()
            return 1

        self._open_session()
        self._setup_samplers()
        self._keep_unobserved()
        if self._trigger is None:
            self._trigger = self._build_trigger()
        if self._on_start is not None:
            self._on_start()

        # Attach selfmeter to context.
        if self._selfmeter is not None:
            self._ctx.selfmeter = self._selfmeter

        sched = self._schedule()

        # Run the scheduler loop (blocks until _stop is set).
        try:
            sched.run(self._stop)
        except Exception:
            logger.exception("スケジューラループ例外")

        self._check_db_file()
        if self._file_loss is FileLoss.EMPTIED:
            saved = False
            if self._owns_storage:
                self._storage.close()
        else:
            saved = self._shut_down()

        return 0 if saved and self._file_loss is None else 1

    def _open_session(self) -> None:
        """Open this run's session row (UNCLEAN-SHUTDOWN-01 compares sessions)."""
        try:
            self._session_id = self._storage.start_session(
                boot_time=self._boot_time,
                hostname=socket.gethostname(),
                procdiag_version=_VERSION,
            )
        except Exception:
            logger.exception("セッション開始記録の例外")
        notice = self._config.budget.throttle_notice()
        if notice:
            self._record_event("config_adjusted", notice)

    def _setup_samplers(self) -> None:
        for name, sampler in self._samplers.items():
            try:
                sampler.setup(self._ctx)
            except Exception as exc:
                logger.exception("サンプラーsetup例外 (name=%s)", name)
                capability = getattr(sampler, "capability", None)
                if capability is not None:
                    self._ctx.lacks(
                        capability,
                        f"{name}: セットアップに失敗したため{capability.label}を"
                        f"観測できていません ({exc})",
                    )

    def _schedule(self) -> TierScheduler:
        """The jobs of this recording, in the order a tick runs them."""
        sched = TierScheduler(
            clock=self._clock,
            sleep=self._sleep,
            on_gap=self._on_gap,
        )

        sc = self._config.sampling
        sched.add("t1_system", sc.system_interval, self._job_system)
        sched.add(
            "t2a_cgroup", sc.cgroup_interval, partial(self._run_sampler, "cgroup")
        )
        job_process = partial(self._run_sampler, "process")

        # T2b interval is a callable so the selfmeter factor is evaluated
        # each scheduling cycle.
        if self._selfmeter is not None:
            sched.add(
                "t2b_process",
                lambda: sc.process_interval * self._selfmeter.factor,
                job_process,
            )
        else:
            sched.add("t2b_process", sc.process_interval, job_process)

        sched.add("t3_disk", sc.disk_interval, partial(self._run_sampler, "disk"))
        sched.add(
            "t3_thermal", sc.thermal_interval, partial(self._run_sampler, "thermal")
        )
        sched.add(
            "t3_service", sc.service_interval, partial(self._job_event_read, "service")
        )
        sched.add(
            "t3_kernel_log",
            sc.kernel_log_interval,
            partial(self._job_event_read, "kernel_log"),
        )
        sched.add("t3_dir", sc.dir_scan_interval, self._job_dir_scan)
        sched.add("flush", self._flush_interval, self._job_flush)

        # PSS pre-check job: only register when pss_precheck_interval > 0.
        if sc.pss_precheck_interval > 0:
            sched.add("pss_precheck", sc.pss_precheck_interval, self._job_pss_precheck)

        # Duration-based stop: add a lightweight polling job to the scheduler
        # that checks the monotonic clock and sets _stop when the duration
        # has elapsed.  Using the scheduler avoids a second thread that would
        # consume the injected sleep in parallel with the main loop.
        if self._duration is not None:
            deadline = self._start_mono + self._duration

            def _check_duration() -> None:
                if self._clock() >= deadline:
                    self._stop.set()

            # Every second at most, so a long system_interval does not stretch
            # the duration.
            sched.add(
                "_duration_check",
                min(sc.system_interval, 1.0),
                _check_duration,
                reports_gap=False,
            )
        return sched

    def _shut_down(self) -> bool:
        """Write what is left and close the session; whether the rows were saved.

        The session is closed even when the last rows cannot be written.  What
        is recorded is written before anything is waited for, so a kill during
        the wait (systemd's TimeoutStopSec) loses none of it; the last reads and
        a walk that still runs come after, in one capped wait, and are written
        by a second flush.
        """
        self._flush("signal")
        try:
            deadline = time.monotonic() + _STOP_WAIT_MAX_SEC
            self._final_event_reads(deadline)
            self._wait_for_dir_walk(deadline)
        except Exception:
            logger.exception("シャットダウン例外")
        saved = self._flush("interval")
        if saved:
            # Roll up the just-flushed final samples so the last (up to one
            # flush-interval + 1 min) of raw data is promoted to *_rollup_1m
            # before raw retention can ever delete it.  Without this, the
            # most diagnostically valuable window — right before a crash or
            # manual stop — is lost from the rollup tables that trend/leak
            # rules read.  rollup_incremental is watermark-based and
            # idempotent, so it is safe on the stop path.
            with self._upkeep("1 分集計"):
                self._storage.rollup_incremental()
        try:
            self._storage.record_event("stopped", "正常終了")
            if self._session_id is not None:
                self._follow_clock(self._session_id)
                self._storage.end_session(self._session_id)
        except sqlite3.Error as exc:
            logger.error("停止を記録 DB に書き込めません: %s", exc)

        if self._owns_storage:
            try:
                self._storage.close()
            except sqlite3.Error:
                pass  # only the rows of the failed final flush, reported above
            except Exception:
                logger.exception("Storage close 例外")
        return saved

    # ------------------------------------------------------------------
    # Signal handling
    # ------------------------------------------------------------------

    def _register_signals(self) -> Dict[int, Any]:
        """Register SIGTERM/SIGINT/SIGHUP handlers if we are in the main thread.

        SIGHUP (the terminal running a foreground ``record`` was closed) is a
        deliberate stop too; without a handler the process would die without
        closing its session, which would read as an unclean shutdown.  When it
        is already ignored, ``nohup`` started the recording to outlive the
        terminal, so it stays ignored.

        Returns the handlers that were replaced, keyed by signal number.
        """
        previous: Dict[int, Any] = {}
        if threading.current_thread() is not threading.main_thread():
            return previous

        def _handler(signum: int, frame: Any) -> None:
            logger.info("シグナル %d を受信しました — 停止します", signum)
            self._stop.set()

        try:
            for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
                if (
                    signum == signal.SIGHUP
                    and signal.getsignal(signum) == signal.SIG_IGN
                ):
                    continue
                # None: the old handler was not installed from Python and
                # cannot be reinstalled from here.
                old = signal.signal(signum, _handler)
                if old is not None:
                    previous[signum] = old
        except (OSError, ValueError):
            # Can happen in non-main threads or restricted environments.
            pass
        return previous


class _DirWalk:
    """One watch-dir walk on a daemon thread.

    The walk gets its own copy of the context so its notes do not race the
    scheduler thread's; the recorder takes its rows and notes once it is done.
    """

    def __init__(self, sampler: Any, ctx: RunContext) -> None:
        self.ctx = copy.copy(ctx)
        self.ctx.notes = []
        self.batches: list[SampleBatch] = []
        # The walk ends by itself within this (one time budget per directory).
        self.budget = sum(wd.time_budget_sec for wd in ctx.config.sampling.watch_dirs)
        self._started = time.monotonic()
        self._thread = threading.Thread(
            target=self._walk, args=(sampler,), name="procdiag-dir-walk", daemon=True
        )
        self._thread.start()

    def _walk(self, sampler: Any) -> None:
        try:
            self.batches = sampler.collect_dirs(self.ctx)
        except Exception:
            logger.exception("ディレクトリ走査例外")

    def running(self) -> bool:
        return self._thread.is_alive()

    def age(self) -> float:
        """Seconds since the walk started."""
        return time.monotonic() - self._started

    def join(self, timeout: float) -> None:
        self._thread.join(timeout)


class _EventRead:
    """One read of an event sampler (service, kernel log) on a daemon thread.

    Like a walk, it works on its own copy of the context, so what it notes and
    what it could not observe do not race the scheduler thread; the recorder
    takes them once the read is done.
    """

    def __init__(self, sampler: Sampler, ctx: RunContext) -> None:
        self.sampler = sampler
        self.ctx = copy.copy(ctx)
        self.ctx.notes = []
        self.ctx.unobserved = dict(ctx.unobserved)
        self.ctx.capabilities = dict(ctx.capabilities)
        self.batches: list[SampleBatch] = []
        self._thread = threading.Thread(
            target=self._read,
            name=f"procdiag-read-{sampler.name or 'sampler'}",
            daemon=True,
        )
        self._thread.start()

    def _read(self) -> None:
        try:
            self.batches = self.sampler.run(self.ctx)
        except Exception:
            logger.exception("サンプラー読み取り例外")

    def running(self) -> bool:
        return self._thread.is_alive()

    def join(self, timeout: float) -> None:
        self._thread.join(timeout)


def _records(batches: list[SampleBatch], table: str) -> list[dict]:
    """Rows of *table* from *batches* as column-name dicts."""
    cols = TABLE_COLUMNS[table]
    return [dict(zip(cols, row)) for b in batches if b.table == table for row in b.rows]
