"""``procdiag usage``: how busy the recorded host was, when, and with what.

It reports and does not judge: ``check`` finds causes.  The numbers come from
the raw samples where they are left, and from the 1-minute rollups before them.

A scan measures each process since the scan before it, so a scan stands for the
recorded time between the two.  Summed over the processes of a program, short
ones are counted right on average: one that lives 2 of the 10 seconds between
scans is seen once in five times, and then counts for all 10.  A process younger
than a second has no CPU value yet: it is taken to use what the other processes
of its program do.
"""

from __future__ import annotations

import math
import time
from bisect import bisect_right
from dataclasses import asdict, dataclass
from itertools import chain, count
from typing import TYPE_CHECKING, Any, Callable, Iterable, NamedTuple, Optional

from .core import Window
from .core.util import (
    dumps_json,
    humanize_bytes,
    humanize_duration,
    local_minute,
    neutralize,
)
from .diagnosis.cpu import _recorded_cpu_count
from .diagnosis.engine import _hole_seconds
from .diagnosis.trend import proc_label, script_label
from .report import _cols, _iso

if TYPE_CHECKING:
    from .storage import Storage

_DAY = 86400.0
_MAX_SLOTS = 12
# Slot lengths in minutes, tried from the shortest; then whole days.
_SLOT_MINUTES = (1, 2, 5, 10, 15, 30, 60, 120, 180, 360, 720)
# Less than this is missing at the ends of a period whenever it is not cut
# exactly where a sample lies.
_EDGE_SEC = 60.0
# Share of the rows without I/O from which the report says so, as in ``check``.
_MISSING_IO_SHOWN = 0.1
# Below this share of the host's CPU the programs leave something unexplained.
_ACCOUNTED = 0.9


@dataclass(frozen=True)
class Program:
    """All processes of one name (and script), added up over the period.

    ``cpu_seconds`` are seconds of one core.  Memory is the RSS of the processes
    at the same moment; the average is over the time the program was seen.
    """

    name: str
    cpu_seconds: float
    cpu_cores_avg: Optional[float]
    mem_max_bytes: Optional[int]
    mem_max_at: Optional[float]
    mem_max_processes: Optional[int]  # at that moment
    mem_avg_bytes: Optional[int]
    io_read_bytes: Optional[int]
    io_write_bytes: Optional[int]
    seen_seconds: float


@dataclass(frozen=True)
class Slot:
    """An equal share of the period; ``None`` is not recorded, never 0."""

    start: float
    end: float
    observed_seconds: float
    cpu_avg_pct: Optional[float]  # 100 is every core of the host
    cpu_max_minute_pct: Optional[float]  # the average of the busiest minute
    cpu_max_minute_at: Optional[float]
    mem_available_min_bytes: Optional[int]
    io_wait_max_pct: Optional[float]  # PSI io some avg10
    top_program: Optional[dict[str, Any]]


@dataclass(frozen=True)
class Period:
    start: float
    end: float
    observed_seconds: float
    gaps: list[dict[str, float]]  # start and end of each stretch not recorded
    is_default: bool


@dataclass(frozen=True)
class Usage:
    period: Period
    cpu_count: Optional[int]
    cpu_avg_pct: Optional[float]  # 100 is every core of the host
    slots: list[Slot]
    host_disk_read_bytes: Optional[int]
    host_disk_write_bytes: Optional[int]
    programs_cpu_cores_avg: Optional[float]  # all programs together
    programs: dict[str, list[Program]]  # by_cpu, by_memory, by_io
    notes: list[str]


# ---------------------------------------------------------------------------
# Reading the recording
# ---------------------------------------------------------------------------


class _Minute(NamedTuple):
    """The host in one minute; *samples* is None for a rollup, a whole minute."""

    ts: float
    cpu: Optional[float]
    samples: Optional[int]
    mem_available: Optional[int]
    io_wait: Optional[float]
    disk_read: Optional[int]
    disk_write: Optional[int]


class _Scan(NamedTuple):
    ts: float
    seconds: float  # the recorded time it stands for
    slot: int


class _Use(NamedTuple):
    """What one program used in one slot."""

    slot: int
    program: str
    core_seconds: Optional[float]
    process_seconds: float  # the scans' seconds, once for each process
    measured_seconds: float  # those of the processes with a CPU value
    mem_max: Optional[int]
    mem_max_at: float
    processes: Optional[int]  # at that moment
    mem_seconds: Optional[float]  # byte seconds
    seconds: float
    io_read: Optional[int]
    io_write: Optional[int]
    rows: int
    io_rows: int


def _window(store: "Storage", since: float, until: Optional[float]) -> Optional[Window]:
    """What was recorded from *since* until before *until*, with its holes."""
    bounds = store.system_bounds(since, before=until)
    if bounds is None:
        return None
    start, end = bounds
    raw = store.time_bounds("sys_samples", start, end)
    if raw is None or raw[1] < end:
        end = min(end + 60, math.inf if until is None else until)
    holes = tuple(
        (_end_of_row(store, a), _start_of_row(store, b))
        for a, b in store.system_holes(start, end, longer_than=_hole_seconds(store))
    )
    return Window(_start_of_row(store, start), end, holes)


def _start_of_row(store: "Storage", ts: float) -> float:
    """When the recording of the row at *ts* began.

    A rollup is stamped with the start of its minute, its first sample may be later.
    """
    samples = store.time_bounds("sys_samples", ts, ts + 60)
    return samples[0] if samples else ts


def _end_of_row(store: "Storage", ts: float) -> float:
    """When the recording of the row at *ts* ended: a rollup is a whole minute."""
    return ts if store.time_bounds("sys_samples", ts, ts) else ts + 60


def _rollup_minutes(store: "Storage", window: Window, table: str) -> list[_Minute]:
    """The minutes before the raw samples in *table*, which expire first, begin."""
    raw = store.time_bounds(table, window.start_ts, window.end_ts)
    rows = store.conn.execute(
        "SELECT ts_min, cpu_avg, NULL, NULL, psi_io_max, NULL, NULL FROM sys_rollup_1m"
        " WHERE ts_min >= ? AND ts_min <= ? AND ts_min < ? ORDER BY ts_min",
        (window.start_ts, window.end_ts, raw[0] // 60 * 60 if raw else math.inf),
    )
    return [_Minute(*row) for row in rows]


def _raw_minutes(store: "Storage", window: Window) -> list[_Minute]:
    rows = store.conn.execute(
        "SELECT CAST(ts / 60 AS INTEGER) * 60.0 AS minute, AVG(cpu_total),"
        " COUNT(cpu_total), MIN(mem_available), MAX(psi_io_some10),"
        " SUM(disk_read_bytes), SUM(disk_write_bytes)"
        " FROM sys_samples WHERE ts >= ? AND ts <= ? GROUP BY minute ORDER BY minute",
        (window.start_ts, window.end_ts),
    )
    return [_Minute(*row) for row in rows]


def _name_programs(store: "Storage") -> None:
    """Fill ``temp.program_name``: processes that differ only in arguments share a name.

    A temporary table belongs to this connection: the recording is not written.
    """
    store.conn.execute(
        "CREATE TEMP TABLE program_name (proc_id INTEGER PRIMARY KEY, name TEXT)"
    )
    store.conn.executemany(
        "INSERT INTO temp.program_name VALUES (?, ?)",
        [
            (proc_id, proc_label(who.name, script_label(who.cmdline), None))
            for proc_id, who in store.proc_identities().items()
        ],
    )


def _uses(
    store: "Storage", scans: list[_Scan], table: str, columns: tuple[str, ...]
) -> list[_Use]:
    """What each program used in each slot, by the rows of *table* at *scans*.

    *columns* are those with the time, the PID, the CPU, the average and the
    largest RSS and the bytes read and written.
    """
    if not scans or not store.has_table(table):
        return []
    conn = store.conn
    conn.execute("DROP TABLE IF EXISTS temp.scan")
    conn.execute("CREATE TEMP TABLE scan (ts REAL PRIMARY KEY, seconds REAL, slot INT)")
    conn.executemany("INSERT INTO temp.scan VALUES (?, ?, ?)", scans)
    ts, pid, cpu, rss, rss_max, read, write = columns
    # CROSS JOIN makes SQLite look the scans up instead of reading all of *table*.
    # Next to a MAX(), the bare columns are those of the row with the maximum.
    rows = conn.execute(f"""
        SELECT slot, program, SUM(cpu * seconds) / 100,
               SUM(listed * seconds), SUM(measured * seconds), MAX(rss_max), ts, processes,
               SUM(rss * seconds), SUM(seconds), SUM(io_read), SUM(io_write),
               SUM(rows), SUM(io_rows)
        FROM (
            SELECT s.ts, s.seconds, s.slot,
                   COALESCE(n.name, 'proc_' || p.proc_id) AS program,
                   SUM(p.{cpu}) AS cpu, COUNT(*) AS listed, COUNT(p.{cpu}) AS measured,
                   SUM(p.{rss}) AS rss,
                   SUM(p.{rss_max}) AS rss_max, NULLIF(COUNT({pid}), 0) AS processes,
                   SUM({read}) * (s.seconds > 0) AS io_read,
                   SUM({write}) * (s.seconds > 0) AS io_write,
                   COUNT(*) * (s.seconds > 0) AS rows,
                   COUNT({read}) * (s.seconds > 0) AS io_rows
            FROM temp.scan s CROSS JOIN {table} p ON p.{ts} = s.ts
            LEFT JOIN temp.program_name n ON n.proc_id = p.proc_id
            GROUP BY s.ts, program
        )
        GROUP BY slot, program""")
    return [_Use(*row) for row in rows]


_RAW_COLUMNS = ("ts", "pid", "cpu_pct", "rss", "rss", "io_read_delta", "io_write_delta")
_ROLLUP_COLUMNS = ("cpu_avg", "rss_avg", "rss_max", "NULL", "NULL")


# ---------------------------------------------------------------------------
# Adding up
# ---------------------------------------------------------------------------


def _sum(values: Iterable[Any]) -> Any:
    """The sum of what was measured; None when nothing was."""
    known = [v for v in values if v is not None]
    return sum(known) if known else None


def _slot_starts(window: Window) -> list[float]:
    """Starts of at most 12 equal slots, on round local times but for the first."""
    zone = time.localtime(window.start_ts).tm_gmtoff
    for length in chain((60 * m for m in _SLOT_MINUTES), count(_DAY, _DAY)):
        first = (window.start_ts + zone) // length * length - zone
        slots = math.ceil((window.end_ts - first) / length)
        if slots <= _MAX_SLOTS:
            break
    return [window.start_ts, *(first + length * i for i in range(1, slots))]


def _weighed(
    minutes: list[_Minute], full_minute: int
) -> list[tuple[float, float, float]]:
    """``(cpu, weight, ts)`` of each minute with a CPU value; a whole one weighs 1."""
    return [
        (m.cpu, 1.0 if m.samples is None else m.samples / full_minute, m.ts)
        for m in minutes
        if m.cpu is not None
    ]


def _average(weighed: list[tuple[float, float, float]]) -> Optional[float]:
    weight = sum(w for _, w, _ in weighed)
    return sum(value * w for value, w, _ in weighed) / weight if weight else None


def _core_seconds(uses: list[_Use]) -> float:
    """The CPU of *uses*, with that of processes too young to be measured."""
    measured = sum(u.measured_seconds for u in uses)
    if not measured:
        return 0.0
    share = sum(u.process_seconds for u in uses) / measured
    return share * sum(u.core_seconds or 0 for u in uses)


def _slot(
    window: Window,
    bounds: tuple[float, float],
    minutes: list[_Minute],
    scanned: float,
    uses: list[_Use],
    full_minute: int,
) -> Slot:
    """One slot from its host *minutes* and its *uses* in *scanned* seconds.

    *full_minute* is the number of samples in a whole minute.
    """
    busy = _weighed(minutes, full_minute)
    # A minute of a few samples, as at the start, is no measure of a minute.
    peak = max([b for b in busy if b[1] >= 0.5] or busy, default=None)
    used, name = max(((_core_seconds([u]), u.program) for u in uses), default=(0, ""))
    return Slot(
        start=bounds[0],
        end=bounds[1],
        observed_seconds=window.observed_hours_between(*bounds) * 3600,
        cpu_avg_pct=_average(busy),
        cpu_max_minute_pct=peak[0] if peak else None,
        cpu_max_minute_at=peak[2] if peak else None,
        mem_available_min_bytes=min(
            (m.mem_available for m in minutes if m.mem_available is not None),
            default=None,
        ),
        io_wait_max_pct=max(
            (m.io_wait for m in minutes if m.io_wait is not None), default=None
        ),
        top_program=({"name": name, "cpu_cores_avg": used / scanned} if used else None),
    )


def _program(name: str, uses: list[_Use], scanned: float) -> Program:
    core_seconds = _core_seconds(uses)
    seconds = sum(u.seconds for u in uses)
    mem_seconds = _sum(u.mem_seconds for u in uses)
    peak = max((u for u in uses if u.mem_max), key=lambda u: u.mem_max, default=None)
    return Program(
        name=name,
        cpu_seconds=core_seconds,
        cpu_cores_avg=core_seconds / scanned if scanned else None,
        mem_max_bytes=peak.mem_max if peak else None,
        mem_max_at=peak.mem_max_at if peak else None,
        mem_max_processes=peak.processes if peak else None,
        mem_avg_bytes=round(mem_seconds / seconds) if mem_seconds else None,
        io_read_bytes=_sum(u.io_read for u in uses),
        io_write_bytes=_sum(u.io_write for u in uses),
        seen_seconds=seconds,
    )


def _top(programs: list[Program], top: int, *fields: str) -> list[Program]:
    """The *top* programs by the sum of *fields*, without those that used nothing."""

    def used(program: Program) -> float:
        return sum(getattr(program, field) or 0 for field in fields)

    return sorted(filter(used, programs), key=used, reverse=True)[:top]


def collect_usage(
    store: "Storage", since: Optional[float], until: Optional[float], top: int
) -> Optional[Usage]:
    """How the host was used in ``[since, until)``; None when nothing is recorded.

    Without *until* the period ends with the recording, without *since* it
    begins 24 hours before its end.
    """
    recorded = store.system_bounds()
    if recorded is None:
        return None
    end = recorded[1] if until is None else min(until, recorded[1])
    asked = max(end - _DAY, recorded[0]) if since is None else since
    window = _window(store, asked, until)
    if window is None:
        return None

    starts = _slot_starts(window)

    def slot_of(ts: float) -> int:
        return max(0, bisect_right(starts, ts) - 1)

    rolled_up = _rollup_minutes(store, window, "sys_samples")
    raw_minutes = _raw_minutes(store, window)

    # A rollup does not say how many scans it holds: it counts for its minute.
    rollup_scans = [
        _Scan(m.ts, 60.0, slot_of(m.ts))
        for m in _rollup_minutes(store, window, "proc_samples")
    ]
    raw_scans: list[_Scan] = []
    for (ts,) in store.conn.execute(
        "SELECT DISTINCT ts FROM proc_samples WHERE ts >= ? AND ts <= ? ORDER BY ts",
        (window.start_ts, window.end_ts),
    ):
        before = raw_scans[-1].ts if raw_scans else max(window.start_ts, ts // 60 * 60)
        seconds = window.observed_hours_between(before, ts) * 3600
        raw_scans.append(_Scan(ts, seconds, slot_of(ts)))

    _name_programs(store)
    raw_uses = _uses(store, raw_scans, "proc_samples", _RAW_COLUMNS)
    per_program = _uses(
        store, rollup_scans, "proc_rollup_1m", ("ts_min", "NULL", *_ROLLUP_COLUMNS)
    )
    per_process = _uses(
        store, rollup_scans, "proc_pid_rollup_1m", ("ts_min", "pid", *_ROLLUP_COLUMNS)
    )

    scanned = [0.0] * len(starts)
    for scan in rollup_scans + raw_scans:
        scanned[scan.slot] += scan.seconds
    slot_minutes: list[list[_Minute]] = [[] for _ in starts]
    for minute in rolled_up + raw_minutes:
        slot_minutes[slot_of(minute.ts)].append(minute)
    slot_uses: list[list[_Use]] = [[] for _ in starts]
    by_name: dict[str, list[_Use]] = {}
    for use in raw_uses + per_program + per_process:
        slot_uses[use.slot].append(use)
        by_name.setdefault(use.program, []).append(use)
    full_minute = max((m.samples or 0 for m in raw_minutes), default=0)
    programs = [_program(name, uses, sum(scanned)) for name, uses in by_name.items()]

    gaps = [(asked, window.start_ts), *window.holes]
    if until is not None:
        gaps.append((window.end_ts, until))
    return Usage(
        period=Period(
            start=asked,
            end=window.end_ts if until is None else until,
            observed_seconds=window.observed_hours * 3600,
            gaps=[{"start": a, "end": b} for a, b in gaps if b - a > _EDGE_SEC],
            is_default=since is None and until is None,
        ),
        cpu_count=_recorded_cpu_count(store),
        cpu_avg_pct=_average(_weighed(rolled_up + raw_minutes, full_minute)),
        slots=[
            _slot(window, bounds, *parts, full_minute)
            for bounds, *parts in zip(
                zip(starts, [*starts[1:], window.end_ts]),
                slot_minutes,
                scanned,
                slot_uses,
            )
        ],
        host_disk_read_bytes=_sum(m.disk_read for m in raw_minutes),
        host_disk_write_bytes=_sum(m.disk_write for m in raw_minutes),
        programs_cpu_cores_avg=(
            sum(p.cpu_seconds for p in programs) / sum(scanned)
            if sum(scanned)
            else None
        ),
        programs={
            "by_cpu": _top(programs, top, "cpu_seconds"),
            "by_memory": _top(programs, top, "mem_max_bytes"),
            "by_io": _top(programs, top, "io_read_bytes", "io_write_bytes"),
        },
        notes=_notes(
            bool(rolled_up),
            raw_minutes[0].ts if raw_minutes else None,
            bool(per_program),
            raw_uses,
        ),
    )


def _notes(
    rolled_up: bool, raw_from: Optional[float], per_program: bool, raw_uses: list[_Use]
) -> list[str]:
    """What the numbers leave out."""
    notes = []
    if rolled_up:
        when = "この期間" if raw_from is None else f"{local_minute(raw_from)} より前"
        notes.append(
            f"{when}は 1 分ごとの集計しか残っていません。空きメモリとディスクの読み書きは"
            "分かりません。短いプロセスが多いプログラムの CPU とメモリは、実際より"
            "多めに出ます。"
        )
    if per_program:
        notes.append(
            "0.6 以前の procdiag の集計を含みます。プロセスが複数あるプログラムの"
            " CPU とメモリは少なめに出ます。"
        )
    rows = sum(u.rows for u in raw_uses)
    unread = 1 - sum(u.io_rows for u in raw_uses) / rows if rows else 0.0
    if unread > _MISSING_IO_SHOWN:
        notes.append(
            f"プロセスの記録の {unread:.0%} は、読み書きの量が分かりません"
            " (root 以外の記録では、他のユーザーの分を読めません)。"
        )
    return notes


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

_TIMES = frozenset({"start", "end", "cpu_max_minute_at", "mem_max_at"})


def _with_iso_times(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _iso(v) if key in _TIMES else _with_iso_times(v)
            for key, v in value.items()
        }
    if isinstance(value, list):
        return [_with_iso_times(v) for v in value]
    return value


def render_json(usage: Usage) -> str:
    return dumps_json(_with_iso_times(asdict(usage)))


_NAME_COLS = 24
_GAPS_LISTED = 3


def _clock(ts: float, form: str) -> str:
    return time.strftime(form, time.localtime(ts))


def _duration(seconds: float) -> str:
    return humanize_duration(round(seconds))


def _cores(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.2f}コア"


def _pct(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.0f}%"


def _short(name: str) -> str:
    """*name* as inert text of at most ``_NAME_COLS`` columns."""
    name = neutralize(name)
    if _cols(name) <= _NAME_COLS:
        return name
    while _cols(name) >= _NAME_COLS:
        name = name[:-1]
    return f"{name}…"


def _table(header: list[str], rows: list[list[str]], *, left: set[int]) -> list[str]:
    """Aligned lines: the columns in *left* to the left, the others to the right."""
    table = [header, *rows]
    widths = [max(map(_cols, column)) for column in zip(*table)]
    lines = []
    for row in table:
        cells = []
        for i, (cell, width) in enumerate(zip(row, widths)):
            pad = " " * (width - _cols(cell))
            cells.append(cell + pad if i in left else pad + cell)
        lines.append(("  " + "  ".join(cells)).rstrip())
    return lines


def _program_table(
    programs: list[Program], columns: dict[str, Callable[[Program], str]]
) -> list[str]:
    if not programs:
        return ["  該当するものは記録にありません"]
    rows = [
        [_short(p.name), *(show(p) for show in columns.values())]
        + [_duration(p.seen_seconds)]
        for p in programs
    ]
    return _table(["プログラム", *columns, "動作時間"], rows, left={0})


def _stars(values: list[Any], pick: Callable[..., Any]) -> list[str]:
    """``*`` beside the worst of *values*, unless they are all the same."""
    known = [v for v in values if v is not None]
    worst = values.index(pick(known)) if len(set(known)) > 1 else None
    return ["*" if i == worst else " " for i in range(len(values))]


def _slot_table(slots: list[Slot], clock: str) -> list[str]:
    cpu = _stars([s.cpu_avg_pct for s in slots], max)
    memory = _stars([s.mem_available_min_bytes for s in slots], min)
    io = _stars([s.io_wait_max_pct for s in slots], max)
    peak_clock = clock if slots[0].end - slots[0].start >= _DAY else "%H:%M"
    rows = []
    for i, slot in enumerate(slots):
        peak = _pct(slot.cpu_max_minute_pct)
        if slot.cpu_max_minute_at is not None:
            peak += f" {_clock(slot.cpu_max_minute_at, peak_clock)}"
        program = "—"
        if slot.cpu_avg_pct is None and not slot.observed_seconds:
            program = "記録なし"
        elif slot.top_program:
            name, cores = slot.top_program.values()
            program = f"{_short(name)} {_cores(cores)}"
        if 0 < slot.observed_seconds < slot.end - slot.start - _EDGE_SEC:
            program += f" (記録は{_duration(slot.observed_seconds)})"
        rows.append(
            [
                _clock(slot.start, clock),
                _pct(slot.cpu_avg_pct) + cpu[i],
                peak,
                humanize_bytes(slot.mem_available_min_bytes) + memory[i],
                _pct(slot.io_wait_max_pct) + io[i],
                program,
            ]
        )
    header = ["開始", "CPU平均 ", "最大の1分", "最小空きメモリ ", "最大I/O待ち "]
    return _table([*header, "CPUをいちばん使ったもの"], rows, left={0, 5})


def _period_lines(period: Period) -> list[str]:
    what = ""
    if period.is_default:
        whole_day = period.end - period.start >= _DAY - _EDGE_SEC
        what = (
            " (記録のある最後の 24 時間)"
            if whole_day
            else " (記録の全体。長い記録では最後の 24 時間)"
        )
    observed = f"記録できた時間: {_duration(period.observed_seconds)}"
    if period.gaps:
        observed += f" ({_duration(period.end - period.start)}のうち)"
    lines = [
        f"期間: {local_minute(period.start)} 〜 {local_minute(period.end)}{what}",
        observed + ("" if period.gaps else " (途切れなし)"),
    ]
    if period.gaps:
        lines.append("記録の無い時間 (暇だったという意味ではありません):")
    lines += [
        f"  {local_minute(gap['start'])} 〜 {local_minute(gap['end'])}"
        f" ({_duration(gap['end'] - gap['start'])})"
        for gap in period.gaps[:_GAPS_LISTED]
    ]
    if len(period.gaps) > _GAPS_LISTED:
        lines.append(f"  ほか {len(period.gaps) - _GAPS_LISTED} か所")
    return lines


def render_text(usage: Usage) -> str:
    slots, cpus = usage.slots, usage.cpu_count
    one_day = _clock(slots[0].start, "%F") == _clock(slots[-1].end, "%F")
    clock = "%H:%M" if one_day else "%m-%d %H:%M"
    every = (
        f"{_duration(slots[1].end - slots[1].start)}ごと。" if len(slots) > 2 else ""
    )
    lines = [
        *_period_lines(usage.period),
        "",
        f"ホスト全体 ({every}CPU は 100% = {f'{cpus} コアすべて' if cpus else '全コア'}。"
        "* は列でいちばん厳しい値)",
        *_slot_table(slots, clock),
        "",
    ]
    if usage.programs_cpu_cores_avg is None:
        lines.append("プロセスの記録がありません。")
    else:
        total = f"全プログラムの合計 {_cores(usage.programs_cpu_cores_avg)}"
        if cpus and usage.cpu_avg_pct is not None:
            host = usage.cpu_avg_pct / 100 * cpus
            total += f"、ホスト全体 {_cores(host)}"
            if usage.programs_cpu_cores_avg < host * _ACCOUNTED:
                total += " (差は、走査に写らない短いプロセスなど)"
        disk = ""
        if usage.host_disk_read_bytes is not None:
            disk = (
                f" (ディスクに届いた量: 読み {humanize_bytes(usage.host_disk_read_bytes)}"
                f"、書き {humanize_bytes(usage.host_disk_write_bytes)})"
            )
        lines += [
            "CPU を使ったプログラム (1.00コア = CPU 1 個を使い切り = top の 100%)",
            f"  平均: {total}",
            *_program_table(
                usage.programs["by_cpu"],
                {
                    "期間の平均": lambda p: _cores(p.cpu_cores_avg),
                    "CPU時間": lambda p: _duration(p.cpu_seconds),
                },
            ),
            "",
            "メモリを使ったプログラム (RSS の合計。共有する分はプロセスの数だけ重なります)",
            *_program_table(
                usage.programs["by_memory"],
                {
                    "最大": lambda p: humanize_bytes(p.mem_max_bytes),
                    "その時刻": lambda p: _clock(p.mem_max_at, clock),
                    "プロセス数": lambda p: str(p.mem_max_processes or "—"),
                    "平均": lambda p: humanize_bytes(p.mem_avg_bytes),
                },
            ),
            "",
            f"ディスクを読み書きしたプログラム{disk}",
            *_program_table(
                usage.programs["by_io"],
                {
                    "読み": lambda p: humanize_bytes(p.io_read_bytes),
                    "書き": lambda p: humanize_bytes(p.io_write_bytes),
                },
            ),
            "",
        ]
    lines += [f"注意: {note}" for note in usage.notes]
    lines.append(
        "原因と対処は procdiag check で調べます。--since / --until で期間を絞れます。"
    )
    return "\n".join(lines)
