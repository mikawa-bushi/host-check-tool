"""Pure-function statistical helpers for the diagnosis rules.

Mirrors the design of netdiag's ``diagnosis/baseline.py`` and
``changepoint.py``: stdlib ``statistics`` only, dataclass return types, and
a strict "data insufficient → return None" policy so callers never have to
guard against nonsensical results from thin observations.

All functions are stateless and have no side-effects; they are safe to call
from any rule's ``evaluate()`` without concern for ordering or concurrency.
"""

from __future__ import annotations

import math
import operator
import re
import statistics
from bisect import bisect_left, bisect_right
from collections import Counter, deque
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from itertools import accumulate, chain, compress
from operator import itemgetter
from typing import (
    TYPE_CHECKING,
    Any,
    Callable,
    Iterable,
    Mapping,
    Optional,
    Sequence,
    TypeVar,
)

from ..core import (
    Confidence,
    Finding,
    Measurement,
    Observation,
    Severity,
    Window,
    covers,
)
from ..core.util import CMDLINE_SAMPLE_CHARS

if TYPE_CHECKING:
    from ..storage import Storage

# ---------------------------------------------------------------------------
# TrendFit — result of linear regression
# ---------------------------------------------------------------------------


@dataclass
class TrendFit:
    """Result of a least-squares linear fit on a time series.

    ``slope_per_hour`` is the rate of change in the same unit as the series
    values (e.g. bytes/hour for RSS).  ``r2`` quantifies how well a straight
    line explains the variance (0–1; 1 is perfect).  ``span_hours`` is the
    time the points cover, holes in the recording left out; ``step_seconds`` is
    the usual spacing of the points.
    """

    slope_per_hour: float
    r2: float
    n: int
    span_hours: float
    step_seconds: float = 60.0


# ---------------------------------------------------------------------------
# Period — result of periodicity detection
# ---------------------------------------------------------------------------


@dataclass
class Period:
    """A detected periodic firing pattern, in the host's local time.

    ``kind`` is ``"daily"`` (same clock-time each day) or ``"hourly"`` (same
    minute each hour).  ``anchor`` is a human-readable representative
    timestamp (HH:MM for daily, :MM for hourly).  ``count`` is the number of
    days (hours) in which a load episode started near the anchor, out of the
    ``cycles`` recorded days (hours) that include the anchor time.
    ``chance`` bounds the probability that episodes starting at random times
    line up this well.  ``tol_sec`` is the tolerance the search used, which is
    not always the one asked for (see :func:`detect_periodicity`).
    """

    kind: str  # "daily" | "hourly"
    anchor: str  # representative time string
    count: int
    cycles: int = 0
    chance: float = 1.0
    tol_sec: float = 0.0


# ---------------------------------------------------------------------------
# fit_linear
# ---------------------------------------------------------------------------


# Rollup rows carry the start of their minute, the row stamped before the
# window start is left out, and the minute in progress at stop is never rolled
# up, so a rollup series spans less than three minutes short of its window.
# The engine gate lets a window two minutes short through, so a series inside
# it spans more than the requirement less five minutes.  On raw series such
# as disk rows or proc_counts this only adds leniency.  Each segment between
# holes in the recording loses that much at its edges.  Rows sampled less often
# than every minute (``process_interval``) lose two steps and a minute instead.
def _series_covers(
    span_hours: float, hours: float, segments: int = 1, step: float = 60.0
) -> bool:
    lost_minutes = 2 * max(step, 60.0) / 60.0 + 1
    return covers(span_hours + segments * lost_minutes / 60, hours)


# A line needs this many points whatever hours a rule asks for.
_FIT_MIN_POINTS = 12
# Past this long a recording holds the points of any sampling interval worth
# using, so it is never what a rule that finds none is short of.
_FIT_SHORTFALL_MAX_HOURS = 6.0


def fit_shortfall_hours(
    store: "Storage",
    window: "Window",
    *sources: tuple[str, str],
    min_points: int = _FIT_MIN_POINTS,
) -> float:
    """Hours of recording still missing before *window* can hold *min_points* points.

    *sources* are ``(table, timestamp column)``; the first with rows in the
    window gives the sampling interval.  *min_points* points stamped every step
    span ``min_points - 1`` steps.  0.0 once the window is that long, so a
    recording that has the points and still no line has nothing to wait for.
    Without this, a rule whose minimum hours were set below that would run, fit
    nothing, and read as healthy.
    """
    if window.observed_hours >= _FIT_SHORTFALL_MAX_HOURS:
        return 0.0
    for table, column in sources:
        if not store.has_table(table):
            continue
        stamps = [
            row[0]
            for row in store.conn.execute(
                f"SELECT DISTINCT {column} FROM {table}"
                f" WHERE {column} BETWEEN ? AND ? ORDER BY 1",
                (window.start_ts, window.end_ts),
            )
        ]
        if stamps:
            break
    else:
        return 0.0
    steps = sorted(b - a for a, b in zip(stamps, stamps[1:]))
    step = steps[len(steps) // 2] if steps else 60.0
    needed = (min_points - 1) * step
    return max(0.0, needed - window.observed_hours * 3600.0) / 3600.0


def fit_linear(
    series: list[tuple[float, float]],
    *,
    min_points: int = _FIT_MIN_POINTS,
    min_span_hours: float = 6.0,
    holes: Sequence[tuple[float, float]] = (),
) -> Optional[TrendFit]:
    """Fit a least-squares line to *(timestamp, value)* pairs.

    *holes* are the stretches with nothing recorded (``Window.holes``).  They
    cut the series into segments, and the slope is fitted within them: each
    segment keeps its own level, so a process that settles at another level
    after the PC was off overnight is not read as growing, and one that grows
    again every day is.  ``span_hours`` adds up the segments.

    Returns ``None`` when there are fewer than *min_points* samples or the
    observation span does not cover *min_span_hours* (see
    :func:`_series_covers`).

    ``slope_per_hour`` is in value-units per hour.  ``r2`` is the coefficient
    of determination: 0 = flat / random, 1 = perfect line.
    """
    pts = sorted(((t, v) for t, v in series if v is not None), key=itemgetter(0))
    return fit_segments(
        _split_at_holes(([t for t, _ in pts], [v for _, v in pts]), holes),
        min_points=min_points,
        min_span_hours=min_span_hours,
    )


# What ``Storage.proc_rollup_columns()`` returns: columns by (proc_id, pid).
ProcessColumns = Mapping[tuple[int, Optional[int]], Mapping[str, Sequence[Any]]]
# The timestamps of a series, ascending, and its values.
Series = tuple[Sequence[float], Sequence[float]]


def _split_at_holes(
    series: Series, holes: Sequence[tuple[float, float]]
) -> list[Series]:
    times, values = series
    cuts = [0, *(bisect_right(times, start) for start, _ in holes), len(times)]
    return [(times[a:b], values[a:b]) for a, b in zip(cuts, cuts[1:]) if a < b]


def positive_steps(*stretches: Sequence[float]) -> list[float]:
    """The times between neighbours in each of *stretches*, shortest first.

    Each is ascending; two rows stamped alike have no time between them.
    """
    steps = sorted(
        chain.from_iterable(map(operator.sub, ts[1:], ts) for ts in stretches)
    )
    return steps[bisect_right(steps, 0.0) :]


def fit_segments(
    segments: Sequence[Series],
    *,
    min_points: int,
    min_span_hours: float,
) -> Optional[TrendFit]:
    """One slope through *segments* of a series, each at its own level.

    See :func:`fit_linear`; a segment is a stretch between holes in the
    recording, or one process of a program that was restarted.
    """
    segments = [(ts, vs) for ts, vs in segments if ts]
    n = sum(len(ts) for ts, _ in segments)
    if n < min_points:
        return None

    span_hours = sum(ts[-1] - ts[0] for ts, _ in segments) / 3600.0
    steps = positive_steps(*(ts for ts, _ in segments))
    step = steps[len(steps) // 2] if steps else 60.0
    if not _series_covers(span_hours, min_span_hours, len(segments), step):
        return None

    if span_hours > 0 and all(vs.count(vs[0]) == len(vs) for _, vs in segments):
        # Most processes never open another file or thread.  The line through
        # values that do not change needs no arithmetic.
        return TrendFit(
            slope_per_hour=0.0, r2=1.0, n=n, span_hours=span_hours, step_seconds=step
        )

    # Hours from the earliest point, so the slope is already in value / hour,
    # and each point's distance from its own segment's mean.
    ts_min = min(ts[0] for ts, _ in segments)
    dxs: list[float] = []
    dys: list[float] = []
    for ts, vs in segments:
        xs = [(t - ts_min) / 3600.0 for t in ts]
        mx = statistics.fmean(xs)
        my = statistics.fmean(vs)
        dxs += [x - mx for x in xs]
        dys += [v - my for v in vs]

    ss_xy = sum(map(operator.mul, dxs, dys))
    ss_xx = sum([dx**2 for dx in dxs])

    if ss_xx == 0.0:
        # Each segment is a single instant — degenerate; cannot fit a line.
        return None

    slope = ss_xy / ss_xx

    # R² = 1 - SS_res / SS_tot, both around each segment's own level
    ss_res = sum([(dy - slope * dx) ** 2 for dx, dy in zip(dxs, dys)])
    ss_tot = sum([dy**2 for dy in dys])
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0.0 else 1.0

    return TrendFit(
        slope_per_hour=slope, r2=r2, n=n, span_hours=span_hours, step_seconds=step
    )


# ---------------------------------------------------------------------------
# Per-process series (shared by the regression-based leak rules)
# ---------------------------------------------------------------------------

# A process that ran for less than this, restarted within one stretch of the
# recording, is left out of its program's trend: a program restarted every few
# minutes grows while it starts up, not because it leaks.  One that ran through
# a short stretch on its own (a PC on for half an hour a day) still counts.
_MIN_RUN_HOURS = 1.0
# A process that starts less than this long before the last row of another
# process of its program continues it: a restart that starts the new process
# before the old one has exited.
_RESTART_OVERLAP_SEC = 300.0
# A process that starts longer than this after the last one of its program
# stopped is a new run of a job (a backup every night), not a restart: a job
# that frees its memory when it ends is no leak, however often it runs.
_RESTART_GAP_SEC = 1800.0
# The time between the rows of a process that has only one, and the least that
# can be between the rows of ``proc_rollup_1m``.
_DEFAULT_STEP_SEC = 60.0


@dataclass
class ProcInstance:
    """One running copy of a program, followed across its restarts.

    ``runs`` are its processes in the order they ran, each ``(pid, series)``.
    Two copies of a program that run side by side are two instances.  The pid
    is None for rows rolled up before procdiag kept processes apart.
    """

    proc_id: int
    runs: list[tuple[Optional[int], Series]]

    @property
    def pid(self) -> Optional[int]:
        """The process running last."""
        return self.runs[-1][0]

    @property
    def pids(self) -> list[int]:
        return [pid for pid, _ in self.runs if pid is not None]

    @property
    def last_value(self) -> float:
        return self.runs[-1][1][1][-1]

    @property
    def last_ts(self) -> float:
        return self.runs[-1][1][0][-1]

    @property
    def step(self) -> float:
        """The usual time between the rows of the process running last."""
        times, _ = self.runs[-1][1]
        steps = sorted(map(operator.sub, times[1:], times))
        return steps[len(steps) // 2] if steps else _DEFAULT_STEP_SEC

    def below(self, limit: float) -> "ProcInstance":
        """The instance with only its rows under *limit*."""
        runs = []
        for pid, (times, values) in self.runs:
            under = [v < limit for v in values]
            if any(under):
                series = (list(compress(times, under)), list(compress(values, under)))
                runs.append((pid, series))
        return ProcInstance(self.proc_id, runs)

    def stopped_before(self, start: float, end: float) -> bool:
        """Whether a process of the program starting at *start* may continue it.

        Its last row is at most ``_RESTART_OVERLAP_SEC`` after *start*, and the
        recording, which ends at *end*, goes on for more than one of its steps
        after that row: otherwise it may be running still, with another worker
        of the program starting beside it.
        """
        return self.pid is None or (
            self.last_ts <= start + _RESTART_OVERLAP_SEC
            and end - self.last_ts > self.step
        )

    def ended_long_before(
        self, start: float, holes: Sequence[tuple[float, float]]
    ) -> bool:
        """Whether a process starting at *start* is too late to be its restart.

        Only recorded time counts, so that a PC switched off at night does not
        end its programs.  Up to a step passes unseen before the first row.
        """
        if self.pid is None or start - self.last_ts <= _RESTART_GAP_SEC:
            return False
        off = sum(max(0.0, min(b, start) - max(a, self.last_ts)) for a, b in holes)
        return start - self.last_ts - off - self.step > _RESTART_GAP_SEC

    def fit(
        self,
        *,
        min_points: int,
        min_span_hours: float,
        holes: Sequence[tuple[float, float]] = (),
    ) -> Optional[TrendFit]:
        """The trend of the instance, each process at its own level."""
        hole_starts = [start for start, _ in holes]
        stretch = [bisect_left(hole_starts, times[0]) for _, (times, _) in self.runs]
        restarted = {k for k, n in Counter(stretch).items() if n > 1}
        return fit_segments(
            [
                segment
                for k, (_, series) in zip(stretch, self.runs)
                if k not in restarted
                or series[0][-1] - series[0][0] >= _MIN_RUN_HOURS * 3600.0
                for segment in _split_at_holes(series, holes)
            ],
            min_points=min_points,
            min_span_hours=min_span_hours,
        )


def reboots(store: "Storage") -> list[tuple[float, float]]:
    """``(last sign of life, boot)`` of each reboot between recording sessions."""
    sessions = store.sessions()
    return [
        (before["last_alive_ts"], after["boot_time"])
        for before, after in zip(sessions, sessions[1:])
        if (after["boot_time"] or 0.0) > (before["last_alive_ts"] or math.inf)
    ]


def proc_instances(
    processes: ProcessColumns,
    column: str,
    *,
    holes: Sequence[tuple[float, float]] = (),
    reboots: Sequence[tuple[float, float]] = (),
) -> list[ProcInstance]:
    """Follow the processes of each program in *processes*.

    *processes* is ``Storage.proc_rollup_columns()``, *holes* is
    ``Window.holes``.  The rows of one PID before and after one of *reboots*
    are two processes.

    A process that starts once another process of the same program has stopped
    continues that one's instance (a restart), unless more than
    ``_RESTART_GAP_SEC`` were recorded in between, and even if the old one's
    last row is up to ``_RESTART_OVERLAP_SEC`` later.  An instance has stopped
    when its last row is more than a step before the last row of any process:
    one that runs to the end of the recording is running still, and a process of
    its program that starts near the end is another worker.  One that starts
    while every instance still runs is a new instance (another worker).  When
    several have stopped, the one that stopped last is continued.  Rows rolled
    up before procdiag kept processes apart (no PID) are one stretch of the
    program that a process with a PID continues whatever the clocks say.  Rows
    whose *column* is NULL are skipped.
    """
    runs: list[tuple[int, Optional[int], Series]] = []
    for (proc_id, pid), columns in processes.items():
        times, values = columns["ts_min"], columns[column]
        if None in values:
            known = [v is not None for v in values]
            times = list(compress(times, known))
            values = list(compress(values, known))
        if times:
            series = (times, list(map(float, values)))
            runs += [
                (proc_id, pid, run)
                for run in (
                    [series] if pid is None else _split_at_holes(series, reboots)
                )
            ]

    end = max((times[-1] for _, _, (times, _) in runs), default=0.0)
    instances: list[ProcInstance] = []
    # The instances of each program that a later process may still continue.
    recent: dict[int, list[ProcInstance]] = {}
    for proc_id, pid, series in sorted(
        runs, key=lambda run: (run[1] is not None, run[2][0][0], run[0], run[1] or 0)
    ):
        start = series[0][0]
        program = recent[proc_id] = [
            i for i in recent.get(proc_id, ()) if not i.ended_long_before(start, holes)
        ]
        stopped = [i for i in program if i.stopped_before(start, end)]
        if stopped:
            max(stopped, key=lambda i: i.last_ts).runs.append((pid, series))
        else:
            instance = ProcInstance(proc_id, [(pid, series)])
            instances.append(instance)
            program.append(instance)
    return instances


def proc_details(obs: Observation) -> dict[str, Any]:
    """The evidence that tells which process a per-process finding is about."""
    ev = obs.evidence
    return {
        "proc_id": ev["proc_id"],
        "process_name": obs.subject,
        "script": ev["script"],
        "pid": ev["pid"],
        "pids": ev["pids"],
        "last_seen": ev["last_seen"],
    }


# What a command-line argument must end in to be shown as the script a program
# runs.  Nothing else of the command line is shown: it may carry passwords.
_SCRIPT_SUFFIXES = (
    ".py",
    ".js",
    ".mjs",
    ".cjs",
    ".ts",
    ".rb",
    ".pl",
    ".php",
    ".sh",
    ".jar",
)


# Programs whose first argument that is no option is the script they run.
_INTERPRETER = re.compile(
    r"(python|node|ruby|perl|php|java|bash|dash|zsh|sh)[\d.]*", re.ASCII
)
# Options that give them something else to run: a module, or code.
_RUNS_NO_SCRIPT = ("-m", "-c", "-e", "-r")


def script_label(cmdline: Optional[str]) -> Optional[str]:
    """The file name of the script *cmdline* runs, when it is safe to show.

    That of :func:`script_path`, or of a script started from its own folder
    (``python3 app.py``).  The latter names no file for certain, so it is for
    people to read and not to tell programs apart.
    """
    path = script_path(cmdline)
    if path:
        return path.rsplit("/", 1)[-1]
    program, *args = _whole_args(cmdline) or [""]
    if not _INTERPRETER.fullmatch(program.rsplit("/", 1)[-1]):
        return None
    for arg in args:
        if arg in _RUNS_NO_SCRIPT:
            return None
        if not arg.startswith("-"):
            return arg if "/" not in arg and _is_plain_script(arg) else None
    return None


def _whole_args(cmdline: Optional[str]) -> list[str]:
    args = (cmdline or "").split()
    # The last one of a long command line may be cut short.
    return args if len(cmdline or "") < CMDLINE_SAMPLE_CHARS else args[:-1]


def _is_plain_script(arg: str) -> bool:
    name = arg.rsplit("/", 1)[-1]
    return (
        name.endswith(_SCRIPT_SUFFIXES)
        and not any(c in "=:@" for c in arg)
        and not any(c.isdigit() for c in name)
    )


def script_path(cmdline: Optional[str]) -> Optional[str]:
    """The path of the script *cmdline* runs, when its file name is safe to show.

    Only an argument that is a path (with a ``/``) to a file with a script
    extension counts, never one with ``=``, ``:`` or ``@`` in it, and only a
    file name without digits: *cmdline* is the first process's, and another
    process of the program may differ from it in digits.  A file that a module
    or another program gets as its argument is no script.
    """
    args = _whole_args(cmdline)
    for before, arg in zip(["", *args], args):
        if arg == "-m":  # python -m module
            return None
        if "/" in arg and _is_plain_script(arg):
            return arg
        is_program = "/" in arg or arg.endswith(_SCRIPT_SUFFIXES)
        if is_program and before and not before.startswith("-"):
            return None  # what follows are its arguments
    return None


def proc_label(name: str, script: Optional[str], pid: Optional[int]) -> str:
    """``python3 uploader.py (PID 2102)``, as far as the script and PID are known."""
    label = f"{name} {script}" if script else name
    return label if pid is None else f"{label} (PID {pid})"


# PIDs a finding lists of the other processes of its program that matched too.
_OTHER_PIDS_SHOWN = 5


def worst_process_per_program(measured: Iterable[Measurement]) -> list[Finding]:
    """The findings of per-process *measured*, one per program.

    A program is ``evidence["proc_id"]``: the processes of one program (a pool
    of workers) are judged one by one but reported as one finding, that of the
    process with the largest measured value among the critical ones, or among all
    when none is.  It counts the other processes that fired and lists a few of
    their PIDs.  Rows rolled up before procdiag kept processes apart have no PID
    and are not counted.
    """
    firing = [(m.observation.value, m.finding) for m in measured if m.finding]
    firing.sort(
        key=lambda pair: (pair[1].severity is Severity.CRITICAL, pair[0]), reverse=True
    )
    by_program: dict[int, list[Finding]] = {}
    for _, finding in firing:
        by_program.setdefault(finding.evidence["proc_id"], []).append(finding)
    kept = []
    for worst, *others in by_program.values():
        pids = list(
            dict.fromkeys(
                f.evidence["pid"]
                for f in others
                if f.evidence["pid"] not in (None, worst.evidence["pid"])
            )
        )
        if pids:
            shown = pids[:_OTHER_PIDS_SHOWN]
            listed = ", ".join(map(str, shown)) + (
                " ほか" if len(pids) > len(shown) else ""
            )
            worst = replace(
                worst,
                summary=f"{worst.summary}。他 {len(pids)} プロセスも同様 (PID {listed})",
                evidence={
                    **worst.evidence,
                    "other_processes": len(pids),
                    "other_pids": shown,
                },
            )
        kept.append(worst)
    return kept


class ProcessTrendRule:
    """What the rules on a growing per-process column of the rollup share.

    Mixed into a :class:`~procdiag.core.MeasuredRule`: ``observe`` fits a line
    to ``_column`` for every program instance (see :func:`proc_instances`), and
    ``report`` names the worst process of each program.  The rule judges the
    slope.
    """

    # Minimum R² for the regression to be considered reliable.
    min_r2: float = 0.9
    # Not thresholds: the underscore keeps them out of ``Rule.tunables()``.
    _column: str
    _unit: float = 1.0

    def recording_shortfall_hours(self, store: "Storage", window: Window) -> float:
        return fit_shortfall_hours(store, window, ("proc_rollup_1m", "ts_min"))

    def observe(self, store: "Storage", window: Window) -> list[Observation]:
        """One Observation per program instance whose trend can be fitted."""
        identities = store.proc_identities()
        observations = []
        for instance in proc_instances(
            store.proc_rollup_columns(window.start_ts, window.end_ts),
            self._column,
            holes=window.holes,
            reboots=reboots(store),
        ):
            fit = self._fit(
                store,
                instance,
                min_points=_FIT_MIN_POINTS,
                min_span_hours=self.min_observation_hours,
                holes=window.holes,
            )
            if fit is None:
                continue
            identity = identities.get(instance.proc_id)
            observations.append(
                Observation(
                    subject=identity.name if identity else f"proc_{instance.proc_id}",
                    identity=identity.cmdline_hash if identity else None,
                    value=fit.slope_per_hour / self._unit,
                    evidence={
                        "proc_id": instance.proc_id,
                        "pid": instance.pid,
                        "pids": instance.pids,
                        "last_seen": instance.last_ts,
                        "script": script_label(identity.cmdline) if identity else None,
                        "r2": fit.r2,
                        "n": fit.n,
                        "span_hours": fit.span_hours,
                        "step_seconds": fit.step_seconds,
                        "last_value": instance.last_value,
                    },
                )
            )
        return observations

    def _fit(
        self, store: "Storage", instance: ProcInstance, **how: Any
    ) -> Optional[TrendFit]:
        return instance.fit(**how)

    def report(self, measured: list[Measurement]) -> list[Finding]:
        return worst_process_per_program(measured)


def observed_fit(obs: Observation, unit: float = 1.0) -> TrendFit:
    ev = obs.evidence
    return TrendFit(
        obs.value * unit,
        ev["r2"],
        ev["n"],
        ev["span_hours"],
        ev.get("step_seconds", 60.0),
    )


def days_until(current: float, limit: float, slope_per_hour: float) -> Optional[float]:
    """Days until a value growing at *slope_per_hour* reaches *limit*.

    ``None`` when the value is not growing or is already at/over the limit.
    """
    if slope_per_hour <= 0:
        return None
    remaining = limit - current
    if remaining <= 0:
        return None
    return remaining / (slope_per_hour * 24.0)


# ---------------------------------------------------------------------------
# confidence_from_fit
# ---------------------------------------------------------------------------


def confidence_from_fit(
    fit: TrendFit,
    *,
    min_observation_hours: float,
    high_r2: float = 0.95,
    high_span_hours: float = 12.0,
    medium_r2: float = 0.90,
) -> Confidence:
    """Map a :class:`TrendFit` to a :class:`~procdiag.core.Confidence` level.

    Shared by the regression-based leak rules (MEM-LEAK / FD-LEAK /
    THREAD-LEAK) so the R²×observation-span ladder lives in one place:

    * ``HIGH``   — ``r2 >= high_r2`` **and** the span covers ``high_span_hours``
    * ``MEDIUM`` — ``r2 >= medium_r2`` **and** the span covers ``min_observation_hours``
    * ``LOW``    — otherwise
    """

    def covered(hours: float) -> bool:
        return _series_covers(fit.span_hours, hours, step=fit.step_seconds)

    if fit.r2 >= high_r2 and covered(high_span_hours):
        return Confidence.HIGH
    if fit.r2 >= medium_r2 and covered(min_observation_hours):
        return Confidence.MEDIUM
    return Confidence.LOW


# ---------------------------------------------------------------------------
# split_runs / find_sustained_episodes
# ---------------------------------------------------------------------------

_T = TypeVar("_T")


def split_runs(items: Iterable[_T], joined: Callable[[_T, _T], bool]) -> list[list[_T]]:
    """*items* in order, cut into runs.

    An item stays in the run of the item before it when ``joined(before, item)``.
    """
    runs: list[list[_T]] = []
    for item in items:
        if runs and joined(runs[-1][-1], item):
            runs[-1].append(item)
        else:
            runs.append([item])
    return runs


def find_sustained_episodes(
    samples: list[tuple[int, float, bool]],
    *,
    min_consecutive: int,
    max_gap_seconds: float = 90.0,
) -> list[tuple[float, float]]:
    """Find runs of consecutive "saturated" minute buckets.

    *samples* is a list of ``(bucket, ts, is_saturated)`` triples (sorted here
    by ``bucket``).  Two saturated buckets are part of the same run while their
    ``bucket`` values are within *max_gap_seconds* of each other; a larger gap
    or an unsaturated bucket ends the current run.  A run qualifies as an
    episode only when it spans at least *min_consecutive* buckets.

    Returns ``(start_ts, end_ts)`` for each qualifying episode.
    """
    ordered = sorted(samples, key=lambda s: s[0])
    saturated = [i for i, (_, _, is_saturated) in enumerate(ordered) if is_saturated]
    # Indexes one apart: no unsaturated sample lies between the two.
    runs = split_runs(
        saturated,
        lambda a, b: b == a + 1 and ordered[b][0] - ordered[a][0] <= max_gap_seconds,
    )
    return [
        (ordered[run[0]][1], ordered[run[-1]][1])
        for run in runs
        if len(run) >= min_consecutive
    ]


# ---------------------------------------------------------------------------
# extrapolate_full
# ---------------------------------------------------------------------------


@dataclass
class Forecast:
    """When a growing value reaches its capacity.

    ``per_day`` is the growth per day of the fit behind ``days_left``, so the
    two always agree: ``days_left * per_day`` is what was left.  ``one_step``
    says most of the growth happened within a short time and the value has not
    risen since, so the line through it says how fast the one step was, not how
    fast the value grows.  ``recent_hours`` is set when the fit is that of the
    last hours alone, because the growth began or sped up in them.
    """

    days_left: float
    per_day: float
    one_step: bool = False
    recent_hours: Optional[float] = None


# A growth is one step when this share of it falls in a window of this share of
# the series' time and the value then stays where the step took it, for at least
# as long as the window: it rises by less than this share of the step again.
# Growth that goes on to the last samples, or comes and goes as a log does, is a
# trend, not a step.
_ONE_STEP_SHARE = 0.7
_ONE_STEP_WINDOW = 1 / 6
_ONE_STEP_AFTERMATH = 0.1


def _biggest_rise(
    points: Sequence[tuple[float, float]], width: float
) -> tuple[float, int]:
    """The biggest rise of the value within *width* seconds, and where it ends.

    Returns the rise and the index of the first point at the value it rises to.
    """
    best, best_end = 0.0, 0
    after: deque[int] = deque()  # indexes within *width* after i, falling values
    last = 0
    for i, (t, value) in enumerate(points):
        while last + 1 < len(points) and points[last + 1][0] - t <= width:
            last += 1
            while after and points[after[-1]][1] < points[last][1]:
                after.pop()
            after.append(last)
        while after and after[0] <= i:
            after.popleft()
        if after and points[after[0]][1] - value > best:
            best, best_end = points[after[0]][1] - value, after[0]
    return best, best_end


def _largest_rise(points: Sequence[tuple[float, float]]) -> float:
    """The most the value rises from an earlier point to a later one."""
    low, best = points[0][1], 0.0
    for _, value in points:
        low = min(low, value)
        best = max(best, value - low)
    return best


def _is_one_step(points: Sequence[tuple[float, float]]) -> bool:
    """Whether *points* rose mostly within a sixth of their time, and then stayed.

    The value that follows the step may fall (an archive unpacked and removed),
    but must not rise by more than a tenth of the step: a log that is rotated
    rises again after each drop, and growth that has just begun rises up to the
    last sample.
    """
    width = (points[-1][0] - points[0][0]) * _ONE_STEP_WINDOW
    total = points[-1][1] - points[0][1]
    if total <= 0 or width <= 0:
        return False
    rise, end = _biggest_rise(points, width)
    if rise < _ONE_STEP_SHARE * total:
        return False
    after = points[end:]
    return (
        after[-1][0] - after[0][0] >= width
        and _largest_rise(after) <= _ONE_STEP_AFTERMATH * rise
    )


# The last hours are a growth of their own when a line explains them this well
# and they rose by this many times the most the value ever rose in as long
# before.  A nightly job, a log between two rotations and a PC used by day rise
# as fast every day, so the line through all the days is the right one for them.
_RECENT_MIN_R2 = 0.9
_RECENT_RISE_FACTOR = 2.0
_RECENT_MIN_HOURS = 6.0


def _recent_forecast(
    points: Sequence[tuple[float, float]], capacity: float, shortest_hours: float
) -> Optional[Forecast]:
    """The soonest forecast from the last hours of *points*, if they stand out.

    Tries the last *shortest_hours*, then twice as long and so on up to half of
    the series, so that growth of any age fills at least most of one stretch.
    A stretch with a hole of a sixth of its length is left out: what was
    written in a hole is not growth anybody saw.
    """
    times = [t for t, _ in points]
    best: Optional[Forecast] = None
    width = shortest_hours * 3600.0
    while 2 * width <= times[-1] - times[0]:
        first = bisect_left(times, times[-1] - width)
        hole = max(b - a for a, b in zip(times[first - 1 :], times[first:]))
        recent, before = points[first:], points[:first]
        fit = fit_linear(recent, min_span_hours=0.0)
        if (
            hole <= width * _ONE_STEP_WINDOW
            and fit is not None
            and fit.slope_per_hour > 0.0
            and fit.r2 >= _RECENT_MIN_R2
        ):
            forecast = _line_forecast(fit, recent[-1][1], capacity)
            if best is None or forecast.days_left < best.days_left:
                rise = recent[-1][1] - recent[0][1]
                if rise >= _RECENT_RISE_FACTOR * _biggest_rise(before, width)[0]:
                    best = replace(forecast, recent_hours=width / 3600.0)
        width *= 2
    return best


def _line_forecast(fit: TrendFit, current: float, capacity: float) -> Forecast:
    per_day = fit.slope_per_hour * 24.0
    return Forecast(days_left=max(0.0, capacity - current) / per_day, per_day=per_day)


def forecast_full(
    series: list[tuple[float, float]],
    capacity: float,
    *,
    min_points: int = 12,
    min_hours: float = 0.0,
) -> Optional[Forecast]:
    """Extrapolate a *used* series to predict when it hits *capacity*.

    ``days_left`` counts from the last observation (0.0 when it is already at
    capacity).  ``None`` when the slope is ≤ 0 (shrinking or flat) or data is
    insufficient.

    Per design doc §6.2 DISK-FULL-01: if 7 days of data are available, the
    most-recent 7-day window is preferred for the slope calculation (to avoid
    a brief historical spike distorting the forecast).

    That line says little about a disk that began to fill yesterday, so the last
    hours are looked at on their own too (see :func:`_recent_forecast`) and win
    when they give fewer days.  *min_hours* is the least a caller lets a forecast
    rest on; the last hours are never fewer than ``_RECENT_MIN_HOURS``.
    """
    pts = sorted((t, v) for t, v in series if v is not None)
    if len(pts) < min_points:
        return None

    last_ts = pts[-1][0]
    seven_days_ago = last_ts - 7 * 86400.0
    recent_pts = [(t, v) for t, v in pts if t >= seven_days_ago]

    # Prefer 7-day window if it has enough points; fall back to full series.
    work_pts = recent_pts if len(recent_pts) >= min_points else pts

    recent = _recent_forecast(pts, capacity, max(min_hours, _RECENT_MIN_HOURS))
    fit = fit_linear(work_pts, min_points=min_points, min_span_hours=0.0)
    if fit is None or fit.slope_per_hour <= 0.0:
        return recent

    whole = _line_forecast(fit, work_pts[-1][1], capacity)
    whole.one_step = _is_one_step(work_pts)
    if recent and (whole.one_step or recent.days_left < whole.days_left):
        return recent
    return whole


def extrapolate_full(
    series: list[tuple[float, float]],
    capacity: float,
    *,
    min_points: int = 12,
) -> Optional[float]:
    """The ``days_left`` of :func:`forecast_full`."""
    forecast = forecast_full(series, capacity, min_points=min_points)
    return None if forecast is None else forecast.days_left


# ---------------------------------------------------------------------------
# detect_periodicity
# ---------------------------------------------------------------------------


# SpikeTrigger re-fires every spike_cooldown_sec under sustained load and stays
# silent for at most its 5-minute storm window; a throttled 1-second tier adds
# up to a minute.  Events closer than this belong to one load episode, and only
# the start of an episode is something a schedule sets.
_EPISODE_GAP_SEC = 360.0
# A schedule recurs in most recorded days (hours), so an hourly pattern needs
# more than the few hours a daily job touches.
_MIN_RECURRENCE = 0.5
_MAX_CHANCE = 0.01
# Random load is often confined to working hours or breaks, so the chance of
# a start near a candidate time comes from the hour before or after it when
# either rate is above the overall one.  One side alone still sees the busy
# hour when the candidate sits at the edge of a shift or a break.
_NEARBY_SEC = 3600.0


def detect_periodicity(
    timestamps: list[float],
    *,
    tol_sec: float = 120.0,
    min_events: int = 3,
    recorded_minutes: Optional[Iterable[float]] = None,
) -> Optional[Period]:
    """Detect an hourly or daily schedule in a list of event timestamps.

    Events at most 6 minutes apart form one load episode, represented by
    its start, so one long load is one event rather than a pattern.  A clock
    time (host local time, as crontab and systemd timers use) is a schedule
    when episodes start within ±*tol_sec* of it in at least *min_events* days
    (hours), in at least half of the recorded days (hours) that include it,
    and when episode starts at random times would line up that well with
    probability below 1 %.  That chance uses the highest of the start rates in
    the hour before the candidate time, the hour after it, and overall.
    Days and hours wrap: a start at 00:00:20 matches an anchor of 23:59:40.
    *tol_sec* is kept between 1 second (the sampling step) and a third of
    the day (hour), beyond which every start would match every time.

    *recorded_minutes* are the start times of the minutes the recorder ran;
    by default every minute from the first to the last event.

    Hourly is checked first and wins: an hourly job also recurs daily, but a
    daily job does not recur in half of the hours.
    """
    if len(timestamps) < min_events:
        return None
    ordered = sorted(timestamps)
    starts = [
        _wall_clock(ts)
        for prev, ts in zip([None, *ordered], ordered)
        if prev is None or ts - prev > _EPISODE_GAP_SEC
    ]
    if recorded_minutes is None:
        span = int((ordered[-1] - ordered[0]) // 60)
        recorded_minutes = [ordered[0] + 60.0 * i for i in range(span + 1)]
    minutes = [int(_wall_clock(ts) // 60) for ts in recorded_minutes]

    for kind, cycle in (("hourly", 3600), ("daily", 86400)):
        tol = min(tol_sec, cycle / 3) if tol_sec >= 1.0 else 1.0
        found = _recurring_time(starts, minutes, cycle, tol, min_events)
        if found is not None:
            phase, count, cycles, chance = found
            minute = int(phase // 60)
            anchor = (
                f"{minute // 60:02d}:{minute % 60:02d}"
                if kind == "daily"
                else f":{minute:02d}"
            )
            return Period(kind, anchor, count, cycles, chance, tol)
    return None


def _wall_clock(ts: float) -> float:
    """*ts* as seconds on the host's local clock, counted as if it were UTC."""
    return datetime.fromtimestamp(ts).replace(tzinfo=timezone.utc).timestamp()


def _recurring_time(
    starts: list[float],
    minutes: list[int],
    cycle: int,
    tol_sec: float,
    min_events: int,
) -> Optional[tuple[float, int, int, float]]:
    """Find the time of *cycle* at which episode *starts* recur least by chance.

    *starts* and *minutes* (recorded minutes) are on the local clock.  Every
    start's time of cycle is tried as a candidate.  Returns ``(phase, count,
    cycles, chance)`` with *phase* in seconds into the cycle, or ``None``.
    """
    per_cycle = cycle // 60
    recorded = Counter(m % per_cycle for m in minutes)
    running = list(
        accumulate((recorded[m % per_cycle] for m in range(3 * per_cycle)), initial=0)
    )

    def rate_between(lo: float, hi: float) -> float:
        """Starts per recorded second at times of cycle in [lo, hi)."""
        span = running[int(hi // 60) + per_cycle] - running[int(lo // 60) + per_cycle]
        n = bisect_left(phases, hi) - bisect_left(phases, lo)
        return n / (60.0 * span) if span > 0 else 0.0

    overall_rate = len(starts) / (max(len(minutes), 1) * 60.0)
    nearby = min(_NEARBY_SEC, cycle / 2)
    # Copies one cycle earlier and later let a window around 23:59 (:59) see
    # the starts just after 00:00 (:00).
    by_phase = sorted(
        (s % cycle + shift, s) for s in starts for shift in (-cycle, 0, cycle)
    )
    phases = [p for p, _ in by_phase]
    # Any window ±tol_sec around a candidate lies inside one of cycle/tol_sec
    # fixed windows 3 * tol_sec wide, so summing their tails bounds the chance
    # of finding such a time anywhere in the cycle.
    windows = cycle / tol_sec
    best: Optional[tuple[float, int, int, float]] = None
    for phase in sorted({s % cycle for s in starts}):
        first: dict[int, float] = {}
        lo = bisect_left(phases, phase - tol_sec)
        hi = bisect_right(phases, phase + tol_sec)
        for p, s in by_phase[lo:hi]:
            offset = p - phase
            n = round((s - offset - phase) / cycle)
            first[n] = min(first.get(n, offset), offset)
        count = len(first)
        cycles = max(recorded[int(phase // 60)], count)
        if count < min_events or count < _MIN_RECURRENCE * cycles:
            continue
        # The candidate's own starts are left out: a real job would otherwise
        # raise the rate it is judged against.
        rate = max(
            overall_rate,
            rate_between(phase - nearby, phase - tol_sec),
            rate_between(phase + tol_sec, phase + nearby),
        )
        # Chance that one day (hour) holds a start inside a fixed window
        # 3 * tol_sec wide, if starts fell at random times at that rate.
        p_window = min(1.0, rate * 3 * tol_sec)
        chance = min(1.0, windows * _binomial_tail(cycles, p_window, count))
        if chance >= _MAX_CHANCE or (best is not None and chance >= best[3]):
            continue
        offsets = sorted(first.values())
        # Spikes trail the scheduled start by seconds to a minute; the lower
        # quartile stays near the start without following one early stray.
        best = ((phase + offsets[(count - 1) // 4]) % cycle, count, cycles, chance)
    return best


def _binomial_tail(n: int, p: float, k: int) -> float:
    """P(X >= k) for X ~ Binomial(n, p), 1 <= k <= n, p > 0, in log space.

    At or below the mean the result is at least about one half; 1.0 is
    returned there, because summing up from pmf(k) underflows to 0 when k is
    far below the mode.
    """
    if p >= 1.0 or k <= n * p:
        return 1.0
    pmf = math.exp(
        math.lgamma(n + 1)
        - math.lgamma(k + 1)
        - math.lgamma(n - k + 1)
        + k * math.log(p)
        + (n - k) * math.log1p(-p)
    )
    total = 0.0
    for i in range(k, n + 1):
        total += pmf
        pmf *= (n - i) / (i + 1) * p / (1.0 - p)
    return min(1.0, total)


# ---------------------------------------------------------------------------
# detect_recurrence
# ---------------------------------------------------------------------------


def detect_recurrence(
    events_by_day: dict[str, bool], weights: Optional[Mapping[str, float]] = None
) -> float:
    """Return the fraction of days on which the event occurred.

    *events_by_day* maps date-string keys (YYYY-MM-DD) to a boolean indicating
    whether the event occurred on that day.  Used by MEM-PRESSURE-01 to
    measure how often chronic memory pressure was observed.  A day counts as
    much as its entry in *weights* (1.0 when it has none), so a day observed
    for only part of it, without the event, says less against it.

    Returns 0.0 for an empty dict.
    """
    if not events_by_day:
        return 0.0
    weights = weights or {}
    total = sum(weights.get(day, 1.0) for day in events_by_day)
    hits = sum(weights.get(day, 1.0) for day, hit in events_by_day.items() if hit)
    return hits / total if total > 0 else 0.0


# ---------------------------------------------------------------------------
# confidence_from_span
# ---------------------------------------------------------------------------


def confidence_from_span(
    span_hours: float,
    n_points: int,
    *,
    high_hours: float = 24.0,
    high_points: int = 10,
    medium_hours: float = 6.0,
) -> Confidence:
    """Confidence for an *extrapolation* rule from observation span / points.

    HIGH needs both a long span and enough points; MEDIUM a moderate span; LOW
    otherwise.  Shared by the time-extrapolation rules (e.g. DISK-FULL-01) so the
    span/points policy lives next to ``confidence_from_fit`` (regression) instead
    of being re-inlined per rule (issue v0.3 §2-7).
    """
    if _series_covers(span_hours, high_hours) and n_points >= high_points:
        return Confidence.HIGH
    if _series_covers(span_hours, medium_hours):
        return Confidence.MEDIUM
    return Confidence.LOW


# ---------------------------------------------------------------------------
# host-specific baseline (weekday × hour median / MAD)
# ---------------------------------------------------------------------------


def learn_baseline(
    series: list[tuple[float, float]],
    *,
    min_per_bin: int = 3,
) -> dict[tuple[int, int], tuple[float, float]]:
    """Learn a ``(weekday, hour) -> (median, MAD)`` baseline from a value series.

    *series* is ``(ts_epoch, value)`` pairs — e.g. ``cpu_avg`` from many days of
    ``sys_rollup_1m``.  Each point is binned by the host-local weekday (0 = Mon)
    and hour; bins with at least *min_per_bin* points get a median and a median
    absolute deviation (MAD).  Sparser bins are omitted.

    Robust statistics (median/MAD) absorb the strong weekday/business-hour
    periodicity of factory edge PCs, so "is 45% CPU normal for *this* host at
    *this* time?" can be answered relative to its own history.  stdlib only.
    """
    bins: dict[tuple[int, int], list[float]] = {}
    for ts, val in series:
        if val is None:
            continue
        dt = datetime.fromtimestamp(ts)
        bins.setdefault((dt.weekday(), dt.hour), []).append(val)

    out: dict[tuple[int, int], tuple[float, float]] = {}
    for key, vals in bins.items():
        if len(vals) < min_per_bin:
            continue
        med = statistics.median(vals)
        mad = statistics.median([abs(v - med) for v in vals])
        out[key] = (med, mad)
    return out


def baseline_deviation(
    baseline: dict[tuple[int, int], tuple[float, float]],
    ts: float,
    value: float,
) -> Optional[float]:
    """Return how many MADs *value* sits from its ``(weekday, hour)`` baseline.

    ``None`` when the bin is unknown or its MAD is zero (no spread to measure
    against).  Positive = above the usual level for this time slot.  Intended as
    *evidence only* — it annotates "+N×普段" without changing detection, so the
    deterministic absolute-threshold rules keep their behaviour.
    """
    dt = datetime.fromtimestamp(ts)
    stats = baseline.get((dt.weekday(), dt.hour))
    if stats is None:
        return None
    med, mad = stats
    if mad <= 0.0:
        return None
    return (value - med) / mad
