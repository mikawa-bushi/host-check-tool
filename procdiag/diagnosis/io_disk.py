"""I/O and disk diagnostic rules.

Design doc reference: §6.2 DISK-FULL-01 / DISK-GROWTH-01 / DISK-JOURNAL-01 /
IO-BOTTLENECK-01.
"""

from __future__ import annotations

import datetime
import math
import statistics
from typing import TYPE_CHECKING, NamedTuple, Optional

from ..core import (
    Capability,
    Confidence,
    Finding,
    GiB,
    MiB,
    Rule,
    Severity,
    SkippedRule,
    Window,
    configure_rule,
    covers,
    register,
)
from ..core.util import local_minute
from .episodes import MINUTE, sustained_minutes
from .trend import Forecast, confidence_from_span, forecast_full

if TYPE_CHECKING:
    from ..config import ProcdiagConfig
    from ..storage import Storage

# ---------------------------------------------------------------------------
# Thresholds
# ---------------------------------------------------------------------------

_DISK_FULL_WARNING_DAYS: float = 30.0
_DISK_FULL_CRITICAL_DAYS: float = 7.0
# A forecast of DISK-FULL-01 / DISK-INODE-01 needs this much of the mount's
# recording, the 6 hours the other trend rules need by default.
_MIN_TREND_HOURS: float = 6.0

# DISK-GROWTH-01
# A daily rate needs the complete scans of a directory to span this long.
_DISK_GROWTH_MIN_SPAN_HOURS: float = 12.0


@register
class DiskFullRule(Rule):
    """Report a disk that is full or will soon be.

    The usage is that of the space a non-root process can write (``used`` +
    ``avail``, as df shows it): ext4 keeps 5% for root by default, and the
    applications fail when the rest is gone.  The latest usage is checked
    against ``warning_pct`` / ``critical_pct`` like ``snapshot`` does, and
    the ``used`` series is extrapolated to that space with
    :func:`~.trend.forecast_full` once the mount's current filesystem covers
    ``min_trend_hours`` of recording.  Rows recorded before ``avail`` existed
    count usage against ``total``.  A mount that is read-only now is not judged:
    nothing can fill it.
    """

    rule_id = "DISK-FULL-01"
    category = "io_disk"
    title = "ディスク満杯予測"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0  # a full disk is decisive at once
    requires_rows = ("disk_samples",)
    what = (
        "disk_samples の最新の使用率 (root 以外が書き込める容量に対する割合) を"
        "確認し、used 系列を線形外挿して、その容量に届くまでの残り日数を算出する"
    )
    why = (
        "満杯になると書き込みエラー・サービス停止が発生する。"
        "事前に傾向を検出して余裕を持って対処できるようにする。"
        "root 用の予約領域はアプリケーションには使えないので、空きに数えない"
    )
    manual_commands = [
        "df -h",
        "du -sh /* | sort -rh | head -20",
    ]

    # Allow tests to override thresholds.
    warning_days: float = _DISK_FULL_WARNING_DAYS
    critical_days: float = _DISK_FULL_CRITICAL_DAYS
    warning_pct: float = 90.0
    critical_pct: float = 95.0
    min_trend_hours: float = _MIN_TREND_HOURS

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run DISK-FULL-01 against the observation window."""
        findings: list[Finding] = []
        for mountpoint, (mrows, also_at) in _current_filesystems(
            store, window, _has_bytes
        ).items():
            last = mrows[-1]
            used, total, capacity = last["used"], last["total"], usable_bytes(last)
            if capacity <= 0 or _column(last, "read_only"):
                continue
            used_pct = used / capacity * 100.0
            shown_pct = _shown_pct(used_pct, self.warning_pct, self.critical_pct)
            forecast, hours = _forecast(
                mrows, window, "used", capacity, self.min_trend_hours
            )

            if forecast is not None and (
                forecast.days_left > self.warning_days or forecast.one_step
            ):
                forecast = None
            by_level = used_pct >= self.warning_pct
            if not (by_level or forecast):
                continue
            critical = used_pct >= self.critical_pct or (
                forecast is not None and forecast.days_left <= self.critical_days
            )

            free = capacity - used
            evidence = {
                "mountpoint": mountpoint,
                "also_mounted_at": also_at,
                "days_left": forecast.days_left if forecast else None,
                "daily_growth_bytes": forecast.per_day if forecast else None,
                "recent_hours": forecast.recent_hours if forecast else None,
                "used_pct": shown_pct,
                "used_bytes": used,
                "avail_bytes": free,
                "total_bytes": total,
                "used_gb": used / GiB,
                "avail_gb": free / GiB,
                "total_gb": total / GiB,
                "avail_recorded": _column(last, "avail") is not None,
                "warning_pct": self.warning_pct,
                "critical_pct": self.critical_pct,
                "critical": critical,
            }

            parts = []
            if by_level:
                parts.append(f"使用率 {shown_pct:.1f}% (空き {free / GiB:.1f} GB)")
            if forecast is not None:
                parts.append(
                    f"残り {forecast.days_left:.1f}日で満杯"
                    f" ({forecast.per_day / GiB:.2f} GB/日の増加{_recent(forecast)})"
                )

            findings.append(
                Finding(
                    rule_id=self.rule_id,
                    severity=Severity.CRITICAL if critical else Severity.WARNING,
                    subject=mountpoint,
                    summary=f"{mountpoint}: " + "、".join(parts) + _also(also_at),
                    evidence=evidence,
                    detected_at=(window.start_ts, window.end_ts),
                    # A measured level is certain; a forecast only as its span.
                    confidence=(
                        Confidence.HIGH
                        if by_level
                        else confidence_from_span(
                            forecast.recent_hours or hours, len(mrows)
                        )
                    ),
                )
            )

        return findings

    def pending_parts(self, store: "Storage", window: Window) -> list[SkippedRule]:
        """The mounts whose days-to-full forecast waits for more recording."""
        mounts = _current_filesystems(store, window, _has_bytes)
        return _forecast_pending(self, mounts, window)

    def coverage_notes(self, store: "Storage", window: Window) -> tuple[str, ...]:
        """The mounts whose growth is one step, so no forecast was judged."""
        mounts = _current_filesystems(store, window, _has_bytes)
        stepped = _one_step_mounts(self, mounts, window, "used", usable_bytes)
        return _one_step_notes(self.rule_id, "使用量", stepped)

    def judged_subjects(self, store: "Storage", window: Window) -> Optional[set[str]]:
        """The mounts measured, less those whose growth is one step."""
        mounts = _current_filesystems(store, window, _has_bytes)
        stepped = _one_step_mounts(self, mounts, window, "used", usable_bytes)
        return _mount_points(mounts, stepped)


def _recent(forecast: Forecast) -> str:
    """The mention that a forecast rests on the last hours alone."""
    hours = forecast.recent_hours
    return f"、直近 {hours:g} 時間の傾き" if hours else ""


def _shown_pct(value: float, *levels: float) -> float:
    """*value* to one decimal, cut instead of rounded where rounding reaches a level.

    94.96% is below the 95% critical level, so it must not read "95.0%".
    """
    shown = round(value, 1)
    if any(value < level <= shown for level in levels):
        return math.floor(value * 10 + 1e-9) / 10
    return shown


# A row with another filesystem UUID than the rows after it is another
# filesystem: a different USB stick or card at the same mount point.  So is one
# whose size changes by more than ``_FILESYSTEM_DRIFT`` from one sample to the
# next: a resized partition, or a medium of another size where no UUID was
# recorded.  A ZFS dataset's size drifts as its pool fills, a little at a time,
# and is still the same filesystem.  A row without a UUID (recorded before
# schema 7, a ZFS dataset, a host without udev) is told by its size alone, since
# a gap in the rows or a jump in the usage is as often a job or a log rotation.
# FS-READONLY-01 asks for the same size to within ``_SAME_SIZE_TOLERANCE``, and
# no other UUID, before it calls a switch to read-only one filesystem.
_SAME_SIZE_TOLERANCE = 0.01
_FILESYSTEM_DRIFT = 0.10


def _same_size(
    a: Optional[int], b: Optional[int], tolerance: float = _SAME_SIZE_TOLERANCE
) -> bool:
    return a is not None and b is not None and abs(a - b) <= tolerance * max(a, b)


def _other_uuid(a: Optional[str], b: Optional[str]) -> bool:
    return a is not None and b is not None and a != b


def _one_filesystem(rows: list) -> list:
    """The last of a mount's *rows*: those of the filesystem it has now.

    A row without a UUID is compared with the UUID of the rows after it.
    """
    first = len(rows) - 1
    uuid = _column(rows[first], "fs_uuid")
    while first > 0:
        prev = rows[first - 1]
        prev_uuid = _column(prev, "fs_uuid")
        if _other_uuid(prev_uuid, uuid) or not _same_size(
            prev["total"], rows[first]["total"], _FILESYSTEM_DRIFT
        ):
            break
        uuid = uuid or prev_uuid
        first -= 1
    return rows[first:]


def _has_bytes(row) -> bool:
    return row["used"] is not None and row["total"] is not None


def _has_inodes(row) -> bool:
    return bool(row["inodes_total"]) and row["inodes_used"] is not None


class _Filesystem(NamedTuple):
    """A mount's current filesystem: its rows, and the mounts that show it too."""

    rows: list
    also_at: list[str]


# Bind mounts and the like show one filesystem under several mount points; two
# are the same when every sample is at the same time with the same size, no other
# UUID, and a usage and free space that differ by no more than a write between two
# reads.
# The free space is part of it: two filesystems of one size and usage with other
# reserved space are not one, and the fuller one must not hide behind the other.
_SAME_FILESYSTEM_USED_BYTES = 16 * MiB


def _written_between(a: Optional[int], b: Optional[int]) -> bool:
    """Whether two reads of one value, or its absence, agree to within a write."""
    if a is None or b is None:
        return a is b
    return abs(a - b) <= _SAME_FILESYSTEM_USED_BYTES


def _same_filesystem(a: list, b: list) -> bool:
    return len(a) == len(b) and all(
        x["ts"] == y["ts"]
        and x["total"] == y["total"]
        and _column(x, "inodes_total") == _column(y, "inodes_total")
        and not _other_uuid(_column(x, "fs_uuid"), _column(y, "fs_uuid"))
        and _written_between(x["used"], y["used"])
        and _written_between(_column(x, "avail"), _column(y, "avail"))
        for x, y in zip(a, b)
    )


def _current_filesystems(
    store: "Storage", window: Window, usable
) -> dict[str, _Filesystem]:
    """Each mount's ``disk_samples`` rows of the filesystem it has now.

    Only the rows *usable* accepts are looked at.  A mount that shows another
    mount's filesystem is listed with that one: a writable mount point if there
    is one, so that a read-only bind mount does not stand for a filesystem that
    can still fill up, and the shortest mount point otherwise.
    """
    by_mount: dict[str, list] = {}
    rows = store.rows("disk_samples", since=window.start_ts, until=window.end_ts)
    for row in rows:
        if usable(row):
            by_mount.setdefault(row["mountpoint"], []).append(row)
    chains = {m: _one_filesystem(mrows) for m, mrows in by_mount.items()}
    found: dict[str, _Filesystem] = {}
    for mount in sorted(
        chains, key=lambda m: (bool(_column(chains[m][-1], "read_only")), len(m), m)
    ):
        chain = chains[mount]
        twin = next(
            (m for m, fs in found.items() if _same_filesystem(fs.rows, chain)), None
        )
        if twin is None:
            found[mount] = _Filesystem(chain, [])
        else:
            found[twin].also_at.append(mount)
    return found


def _column(row, name: str):
    """``row[name]``, or None for a column an older DB does not have."""
    return row[name] if name in row.keys() else None


def usable_bytes(row) -> int:
    """What a non-root process can fill on a ``disk_samples`` *row*.

    ``used + avail``, as df counts it; ``total`` for a row recorded before
    ``avail`` existed.
    """
    avail = _column(row, "avail")
    return row["used"] + avail if avail is not None else row["total"]


def _forecast(
    rows: list, window: Window, column: str, capacity: float, min_hours: float
) -> tuple[Optional[Forecast], float]:
    """The forecast of one filesystem's *column* series, and the hours it covers.

    None unless *rows* cover *min_hours* of recording: a stick filled for a
    few minutes, or one large copy in an hour, is not a trend.  None too for one
    that is read-only now: it cannot fill up.
    """
    hours = _recorded_hours(rows, window)
    if _column(rows[-1], "read_only") or not covers(hours, min_hours):
        return None, hours
    series = [(r["ts"], float(r[column])) for r in rows]
    return forecast_full(series, capacity, min_points=3, min_hours=min_hours), hours


# A step between two rows of a mount over this many times the usual step around
# it is time the mount was away (a stick that was unplugged).  The usual step is
# the median of this many on each side, as ``disk_interval`` may change.
_AWAY_FACTOR = 3.0
_NEARBY_STEPS = 8


def _recorded_hours(rows: list, window: Window) -> float:
    """The hours recorded with the mount there, from its first row to its last."""
    stamps = [r["ts"] for r in rows]
    hours = window.observed_hours_between(stamps[0], stamps[-1])
    steps = [b - a for a, b in zip(stamps, stamps[1:])]
    usual = statistics.median(steps) if steps else 0.0
    for i, step in enumerate(steps):
        if step > _AWAY_FACTOR * usual:
            nearby = steps[max(0, i - _NEARBY_STEPS) : i]
            nearby += steps[i + 1 : i + 1 + _NEARBY_STEPS]
            if step > _AWAY_FACTOR * statistics.median(nearby):
                hours -= window.observed_hours_between(stamps[i], stamps[i + 1])
    return hours


_FORECAST_PART = "残り日数の予測"


def _forecast_pending(
    rule: "DiskFullRule | DiskInodeRule",
    mounts: dict[str, _Filesystem],
    window: Window,
) -> list[SkippedRule]:
    """One entry for each mount whose forecast the recording is too short for.

    Each says how many more hours the mount's current filesystem needs.  The
    usage level is judged whatever the recording, so only the forecast waits.
    A read-only mount has none to wait for.
    """
    pending = []
    for mount, fs in mounts.items():
        if _column(fs.rows[-1], "read_only"):
            continue
        hours = _recorded_hours(fs.rows, window)
        if not covers(hours, rule.min_trend_hours):
            pending.append(
                SkippedRule(
                    rule_id=rule.rule_id,
                    title=rule.title,
                    required_hours=rule.min_trend_hours,
                    remaining_hours=max(rule.min_trend_hours - hours, 0.1),
                    part=_FORECAST_PART,
                    subject=mount,
                )
            )
    return pending


def _also(also_at: list[str]) -> str:
    """The summary's mention of the other mount points of the same filesystem."""
    return f" (同じファイルシステム: {', '.join(also_at)})" if also_at else ""


def _one_step_mounts(
    rule: "DiskFullRule | DiskInodeRule",
    mounts: dict[str, _Filesystem],
    window: Window,
    column: str,
    capacity_of,
) -> list[str]:
    """The mounts whose forecast would be a finding if one step were growth."""
    stepped = []
    for mount, fs in mounts.items():
        capacity = capacity_of(fs.rows[-1])
        if capacity <= 0:
            continue
        forecast, _ = _forecast(fs.rows, window, column, capacity, rule.min_trend_hours)
        if forecast and forecast.one_step and forecast.days_left <= rule.warning_days:
            stepped.append(mount)
    return stepped


def _mount_points(mounts: dict[str, _Filesystem], left_out: list[str]) -> set[str]:
    """Every mount point of *mounts* but those of the *left_out* filesystems.

    Nor those that are read-only now, which no rule about filling up judges.
    """
    return {
        point
        for mount, fs in mounts.items()
        if mount not in left_out and not _column(fs.rows[-1], "read_only")
        for point in (mount, *fs.also_at)
    }


def _one_step_notes(rule_id: str, what: str, mounts: list[str]) -> tuple[str, ...]:
    if not mounts:
        return ()
    return (
        f"{rule_id}: {what}の増加の大半が短い間の一度の大きな増加で、そのあとは"
        "増えていません。傾向とは見なせないため、満杯までの残り日数を判定していません"
        " (増え続ければ、次の診断で判定します): " + "、".join(mounts),
    )


# ---------------------------------------------------------------------------
# IO-BOTTLENECK-01
# ---------------------------------------------------------------------------


@register
class IoBottleneckRule(Rule):
    """Detect sustained I/O pressure by watching ``psi_io_some10``.

    A minute counts when ``psi_io_some10`` was above the threshold for at least
    half of it; the rule fires WARNING for the longest run of at least
    ``min_duration_minutes`` such minutes (see ``episodes``), so seconds of
    pressure and recording gaps are never read as minutes.  The evidence block
    ranks the processes by what they read and wrote during that run, from
    ``proc_samples``.  When some or all per-process I/O counters are NULL
    (non-root execution), it lists the cgroups of ``cg_samples`` too, and blames
    a cgroup when that one did much more I/O than every readable process
    together; when neither source has data, the rule is silent.
    """

    rule_id = "IO-BOTTLENECK-01"
    category = "io_disk"
    title = "I/Oボトルネック"
    default_severity = Severity.WARNING
    min_observation_hours = 0.5
    requires_rows = ("sys_samples", "sys_samples.psi_io_some10")
    requires_observed = (Capability.PSI,)
    what = (
        "psi_io_some10 が閾値を超えていた秒が 1 分の半分以上を占める分を数え、"
        "それが 15分以上連続している場合に発火する。"
        "原因プロセスは、その間の読み書きの量で選ぶ"
    )
    why = (
        "I/O圧迫が継続するとアプリケーションの応答遅延・タイムアウトが発生する。"
        "原因プロセスを特定して対処できるようにする"
    )
    manual_commands = [
        "iostat -x 1 5",
        "iotop -ao",
    ]

    psi_threshold: float = 30.0
    min_duration_minutes: float = 15.0
    top_n: int = 5
    positive_tunables = ("top_n",)

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run IO-BOTTLENECK-01 against the observation window."""
        sys_rows = store.rows(
            "sys_samples",
            since=window.start_ts,
            until=window.end_ts,
        )
        if not sys_rows:
            return []

        pressure = [
            (
                row["ts"],
                row["psi_io_some10"] is not None
                and row["psi_io_some10"] > self.psi_threshold,
            )
            for row in sys_rows
        ]
        episodes = sustained_minutes(
            pressure, min_minutes=max(1, math.ceil(self.min_duration_minutes))
        )
        if not episodes:
            return []

        ep_start, ep_end = max(episodes, key=lambda ep: ep[1] - ep[0])
        ep_stop = ep_end + MINUTE
        duration_minutes = (ep_stop - ep_start) / MINUTE

        pressures = [
            row["psi_io_some10"]
            for row in sys_rows
            if ep_start <= row["ts"] < ep_stop and row["psi_io_some10"] is not None
        ]
        psi_avg = sum(pressures) / len(pressures)

        # The culprits are ranked by what they read and wrote while the pressure
        # lasted, not over the whole window.
        proc_rows = [
            r
            for r in store.rows("proc_samples", since=ep_start, until=ep_stop)
            if r["ts"] < ep_stop
        ]
        readable = [
            r
            for r in proc_rows
            if r["io_write_delta"] is not None or r["io_read_delta"] is not None
        ]
        writers = _top_io(readable, "proc_id", "io_read_delta", "io_write_delta")
        groups: list[tuple[int, int, int]] = []
        confidence = Confidence.HIGH

        # Without root the counters of other users' processes are NULL.  The
        # cgroups count them, and say whether one of them did the I/O.
        if len(readable) < len(proc_rows) or not proc_rows:
            cg_rows = [
                r
                for r in store.rows("cg_samples", since=ep_start, until=ep_stop)
                if r["ts"] < ep_stop
                and (
                    r["io_wbytes_delta"] is not None or r["io_rbytes_delta"] is not None
                )
            ]
            if not cg_rows and not readable:
                # Neither proc nor cgroup data — stay silent.
                return []
            groups = _top_io(cg_rows, "cg_id", "io_rbytes_delta", "io_wbytes_delta")
            seen = sum(read + write for _, read, write in writers)
            most = sum(groups[0][1:]) if groups else 0
            if not readable or most > _HIDDEN_IO_FACTOR * seen:
                confidence = Confidence.LOW

        top_writers = [
            {"name": store.proc_name(i)} | _io_megabytes(read, write)
            for i, read, write in writers[: self.top_n]
        ]
        top_cg_writers = [
            {"unit_path": store.cg_unit_path(i)} | _io_megabytes(read, write)
            for i, read, write in groups[: self.top_n]
        ]

        evidence = {
            "psi_io_avg": psi_avg,
            "threshold": self.psi_threshold,
            "duration_minutes": duration_minutes,
            "episode_start": ep_start,
            "episode_end": ep_end,
            "top_writers": top_writers,
            "top_cg_writers": top_cg_writers,
            "confidence": confidence.value,
        }

        summary = (
            f"I/O圧迫 psi_io_some10={psi_avg:.1f}% が"
            f" {duration_minutes:.1f}分間継続"
        )

        return [
            Finding(
                rule_id=self.rule_id,
                severity=Severity.WARNING,
                subject="io/psi",
                summary=summary,
                evidence=evidence,
                detected_at=(ep_start, ep_end),
                confidence=confidence,
            )
        ]


# A cgroup that read and wrote this many times what every readable process did
# together holds a process procdiag could not read.  Less than that can be the
# readahead and metadata only the cgroup counts.
_HIDDEN_IO_FACTOR = 2.0


def _top_io(
    rows: list, key: str, read_col: str, write_col: str
) -> list[tuple[int, int, int]]:
    """``(id, bytes read, bytes written)`` of each id with I/O, the most first."""
    totals: dict[int, list[int]] = {}
    for row in rows:
        read_write = totals.setdefault(row[key], [0, 0])
        read_write[0] += row[read_col] or 0
        read_write[1] += row[write_col] or 0
    ranked = sorted(totals.items(), key=lambda kv: sum(kv[1]), reverse=True)
    return [(i, read, write) for i, (read, write) in ranked if read + write]


def _io_megabytes(read: int, write: int) -> dict[str, float]:
    return {
        "read_mb_total": read / MiB,
        "write_mb_total": write / MiB,
        "io_mb_total": (read + write) / MiB,
    }


# ---------------------------------------------------------------------------
# DISK-GROWTH-01
# ---------------------------------------------------------------------------


@register
class DiskGrowthRule(Rule):
    """Detect rapid directory growth from ``dir_samples``.

    Computes the daily growth rate per ``path`` as ``(last - first) / days``
    over the complete scans: a scan cut short by its time budget
    (``is_estimate``) counted only part of the directory.  A window whose scans
    were all cut short is not evaluated.  Scans from before the path's mount
    point got the filesystem it has now (a disk mounted later, another stick)
    measured something else and are left out.
    Fires INFO when the rate exceeds the threshold; escalates to WARNING when
    the rate exceeds twice the threshold.  When the directory lies on the
    same mount-point as a DISK-FULL-01 finding the engine will fold this
    finding into that parent via ``_FOLD_INTO``.
    """

    rule_id = "DISK-GROWTH-01"
    category = "io_disk"
    title = "ディレクトリ急増"
    default_severity = Severity.INFO
    min_observation_hours = _DISK_GROWTH_MIN_SPAN_HOURS
    requires_rows = ("dir_samples", "dir_samples.size_bytes")
    what = (
        "dir_samples のパスごとに、完了した走査が 12 時間以上にわたる期間の増分を計算し、"
        "日次増分が閾値を超えたら発火する"
    )
    why = (
        "急激なディレクトリ肥大はディスク満杯の前兆であることが多く、"
        "早期に原因を特定することで満杯を未然に防げる"
    )
    manual_commands = [
        "du -sh <path>/*",
        "du -sh /* | sort -rh | head -20",
    ]

    threshold_bytes_per_day: int = 100 * MiB  # 100 MB/day
    warn_multiplier: float = 2.0

    def missing_rows(self, store: "Storage", window: Window) -> tuple[str, ...]:
        """A complete scan, when the window has scans of the watched directories."""
        rows = store.rows("dir_samples", since=window.start_ts, until=window.end_ts)
        if not rows or any(_complete(row) for row in rows):
            return ()
        return ("dir_samples (時間内に終わった走査)",)

    def coverage_notes(self, store: "Storage", window: Window) -> tuple[str, ...]:
        """The directories cut-short scans leave without two complete ones.

        Growth needs two complete scans.  A directory scanned to the end once
        or never in the window is named, however many scans were cut short.
        """
        rows = store.rows("dir_samples", since=window.start_ts, until=window.end_ts)
        done: dict[str, int] = {}
        cut: dict[str, int] = {}
        for row in rows:
            if row["size_bytes"] is None:
                continue
            counts = done if _complete(row) else cut
            counts[row["path"]] = counts.get(row["path"], 0) + 1
        short = [path for path in cut if done.get(path, 0) < 2]
        if not short:
            return ()
        return (
            f"{self.rule_id}: 走査が時間内に終わらず、完了した走査が 2 回に満たず"
            "増分を判定できません: "
            + "、".join(f"{p} (完了 {done.get(p, 0)} 回)" for p in short),
        )

    def judged_subjects(self, store: "Storage", window: Window) -> Optional[set[str]]:
        """The directories whose complete scans span long enough for a daily rate."""
        shortest = _DISK_GROWTH_MIN_SPAN_HOURS * 3600.0
        return {
            path
            for path, (_, series) in _growth_series(store, window).items()
            if series and series[-1][0] - series[0][0] >= shortest
        }

    def recording_shortfall_hours(self, store: "Storage", window: Window) -> float:
        """Hours until some directory's complete scans span 12 hours.

        The scans of a recording of 12 hours span less: the first is at its
        start and the last up to one scan interval before its end.
        """
        spans = [
            series[-1][0] - series[0][0]
            for _, series in _growth_series(store, window).values()
            if len(series) >= 2
        ]
        if not spans:
            return 0.0
        return max(0.0, _DISK_GROWTH_MIN_SPAN_HOURS - max(spans) / 3600.0)

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run DISK-GROWTH-01 against the observation window."""
        findings: list[Finding] = []

        for path, (mountpoint, series) in _growth_series(store, window).items():
            if len(series) < 2:
                continue

            t_start, size_start = series[0]
            t_end, size_end = series[-1]

            span_days = (t_end - t_start) / 86400.0
            if span_days * 24.0 < _DISK_GROWTH_MIN_SPAN_HOURS:
                continue

            growth_total = size_end - size_start
            if growth_total <= 0:
                continue

            daily_growth = growth_total / span_days

            if daily_growth < self.threshold_bytes_per_day:
                continue

            severity = (
                Severity.WARNING
                if daily_growth >= self.threshold_bytes_per_day * self.warn_multiplier
                else Severity.INFO
            )

            threshold_mb = self.threshold_bytes_per_day / MiB
            evidence = {
                "path": path,
                "daily_growth_mb": daily_growth / MiB,
                "daily_growth_bytes": daily_growth,
                "threshold_mb": threshold_mb,
                "observation_days": span_days,
                "start_gb": size_start / GiB,
                "end_gb": size_end / GiB,
                "mountpoint": mountpoint,
            }

            # Subject includes mountpoint when known so engine.fold can match.
            subject = mountpoint if mountpoint is not None else path

            summary = (
                f"{path}: 日次増分 {daily_growth / MiB:.0f} MB/日"
                f" (閾値 {round(threshold_mb, 2):g} MB/日)"
            )

            # Confidence based on observation span.
            if span_days >= 3.0 and len(series) >= 10:
                confidence = Confidence.HIGH
            elif span_days >= 1.0:
                confidence = Confidence.MEDIUM
            else:
                confidence = Confidence.LOW

            findings.append(
                Finding(
                    rule_id=self.rule_id,
                    severity=severity,
                    subject=subject,
                    summary=summary,
                    evidence=evidence,
                    detected_at=(window.start_ts, window.end_ts),
                    confidence=confidence,
                )
            )

        return findings


def _growth_series(
    store: "Storage", window: Window
) -> dict[str, tuple[Optional[str], list[tuple[float, int]]]]:
    """Each watched path's mount point and complete scans, ``(ts, bytes)`` by time.

    The mount point is the longest one in ``disk_samples`` that holds the path.
    Only the scans of the filesystem it has now are kept: those before it was
    first seen there, while disks were already being recorded, saw the empty
    mount point or another medium.
    """
    rows_of: dict[str, list] = {}
    disk_rows = store.rows("disk_samples", since=window.start_ts, until=window.end_ts)
    for row in disk_rows:
        if _has_bytes(row):
            rows_of.setdefault(row["mountpoint"], []).append(row)
    since = {}
    for mount, rows in rows_of.items():
        first = _one_filesystem(rows)[0]["ts"]
        since[mount] = first if first > disk_rows[0]["ts"] else window.start_ts

    found: dict[str, tuple[Optional[str], list[tuple[float, int]]]] = {}
    for row in store.rows("dir_samples", since=window.start_ts, until=window.end_ts):
        if not _complete(row):
            continue
        path = row["path"]
        if path not in found:
            holding = [m for m in since if f"{path}/".startswith(m.rstrip("/") + "/")]
            found[path] = (max(holding, key=len, default=None), [])
        mount, series = found[path]
        if mount is None or row["ts"] >= since[mount]:
            series.append((row["ts"], int(row["size_bytes"])))
    return found


def _complete(row) -> bool:
    """Whether a ``dir_samples`` row is a size: read, and not cut short."""
    return row["size_bytes"] is not None and not row["is_estimate"]


# ---------------------------------------------------------------------------
# DISK-JOURNAL-01
# ---------------------------------------------------------------------------


@register
class DiskJournalRule(Rule):
    """Detect an oversized systemd journal directory.

    Queries ``dir_samples`` for paths beginning with ``/var/log/journal`` and
    fires WARNING when the latest size exceeds
    ``config.rules.journal_size_warn_gb``.  The proposal includes the
    ``SystemMaxUse`` journald configuration snippet.  A window with watched
    directories but no measured journal path is not evaluated: the size of
    ``/var/log`` does not tell the journal's.
    """

    rule_id = "DISK-JOURNAL-01"
    category = "io_disk"
    title = "journaldサイズ超過"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0  # single-point check; no trend needed
    requires_rows = ("dir_samples", "dir_samples.size_bytes")
    what = (
        "dir_samples の /var/log/journal* パスの最新サイズが"
        " journal_size_warn_gb 閾値を超えているか確認する"
    )
    why = (
        "journald が肥大化するとディスクを圧迫し、"
        "サービス停止の遠因になる。SystemMaxUse 設定で上限を設けることが推奨される"
    )
    manual_commands = [
        "journalctl --disk-usage",
        "du -sh /var/log/journal/",
    ]

    # Default threshold; ``configure`` replaces it with
    # ``config.rules.journal_size_warn_gb`` when the engine runs the rule.
    journal_size_warn_gb: float = 4.0
    journal_path_prefix: str = "/var/log/journal"

    def configure(self, config: "ProcdiagConfig") -> None:
        """Take the warning threshold from ``config.rules.journal_size_warn_gb``.

        An explicit ``rules.overrides["DISK-JOURNAL-01"]`` entry still wins.
        """
        self.journal_size_warn_gb = config.rules.journal_size_warn_gb
        super().configure(config)

    def missing_rows(self, store: "Storage", window: Window) -> tuple[str, ...]:
        """A measured journal path, when the window has watched directories."""
        rows = store.rows("dir_samples", since=window.start_ts, until=window.end_ts)
        if not rows or any(
            row["path"].startswith(self.journal_path_prefix)
            and row["size_bytes"] is not None
            for row in rows
        ):
            return ()
        return (f"dir_samples ({self.journal_path_prefix})",)

    def judged_subjects(self, store: "Storage", window: Window) -> Optional[set[str]]:
        """The paths whose latest size is one: a scan cut short counted only a part."""
        rows = store.rows("dir_samples", since=window.start_ts, until=window.end_ts)
        latest = {row["path"]: row for row in rows if row["size_bytes"] is not None}
        return {path for path, row in latest.items() if _complete(row)}

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run DISK-JOURNAL-01 against the observation window."""
        dir_rows = store.rows(
            "dir_samples",
            since=window.start_ts,
            until=window.end_ts,
        )

        # Collect the latest size for each journal path.
        latest: dict[str, tuple[float, int]] = {}  # path → (ts, size_bytes)
        for row in dir_rows:
            path = row["path"]
            if not path.startswith(self.journal_path_prefix):
                continue
            size = row["size_bytes"]
            ts = row["ts"]
            if size is None:
                continue
            if path not in latest or ts > latest[path][0]:
                latest[path] = (ts, int(size))

        findings: list[Finding] = []
        warn_bytes = self.journal_size_warn_gb * GiB

        for path, (ts, size_bytes) in latest.items():
            if size_bytes <= warn_bytes:
                continue

            size_gb = size_bytes / GiB
            latest_ts_str = datetime.datetime.fromtimestamp(ts).strftime(
                "%Y-%m-%d %H:%M"
            )

            evidence = {
                "path": path,
                "size_gb": size_gb,
                "size_bytes": size_bytes,
                "warn_gb": self.journal_size_warn_gb,
                "latest_ts_str": latest_ts_str,
            }

            summary = (
                f"journald ディレクトリ {path} が"
                f" {size_gb:.2f} GB (閾値 {self.journal_size_warn_gb} GB)"
            )

            findings.append(
                Finding(
                    rule_id=self.rule_id,
                    severity=Severity.WARNING,
                    subject=path,
                    summary=summary,
                    evidence=evidence,
                    detected_at=(window.start_ts, window.end_ts),
                    confidence=Confidence.HIGH,
                )
            )

        return findings


# ---------------------------------------------------------------------------
# DISK-INODE-01
# ---------------------------------------------------------------------------


@register
class DiskInodeRule(Rule):
    """Detect inode exhaustion — "No space left on device" with free bytes.

    Millions of small files (spool, cache, session files) can use up a
    filesystem's inode table long before its bytes run out.  Byte-based
    DISK-FULL-01 cannot see that, so this rule checks the latest inode usage
    per mount-point and extrapolates its growth like DISK-FULL-01 does, from
    ``min_trend_hours`` of the mount's current filesystem.  A read-only mount
    takes no new file, so it is not judged.
    Filesystems without a fixed inode table (btrfs) record NULL and are skipped.
    """

    rule_id = "DISK-INODE-01"
    category = "io_disk"
    title = "inode 枯渇"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0  # the current usage alone is decisive
    requires_schema = ("disk_samples.inodes_total", "disk_samples.inodes_used")
    requires_rows = ("disk_samples", "disk_samples.inodes_total")
    what = "disk_samples の inodes_used / inodes_total の最新値と増加傾向を確認する"
    why = (
        "小さなファイルが大量にあると、容量に空きがあっても inode が尽きて"
        "書き込みが失敗する。容量ベースの DISK-FULL-01 では検出できない"
    )
    manual_commands = [
        "df -i",
        "sudo du --inodes -x / 2>/dev/null | sort -n | tail -20",
    ]

    warning_pct: float = 90.0
    critical_pct: float = 95.0
    warning_days: float = _DISK_FULL_WARNING_DAYS
    critical_days: float = _DISK_FULL_CRITICAL_DAYS
    min_trend_hours: float = _MIN_TREND_HOURS

    def configure(self, config: "ProcdiagConfig") -> None:
        """Apply the overrides, and read DISK-FULL-01's levels as it will."""
        super().configure(config)
        full, _ = configure_rule(DiskFullRule, config)
        self._bytes_levels = (full.warning_pct, full.critical_pct)

    # The capacity figure of a finding is cut at DISK-FULL-01's levels, so it
    # does not read as one that rule would flag when it is not.
    _bytes_levels: tuple[float, float] = (
        DiskFullRule.warning_pct,
        DiskFullRule.critical_pct,
    )

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run DISK-INODE-01 against the observation window."""
        findings: list[Finding] = []
        for mountpoint, (mrows, also_at) in _current_filesystems(
            store, window, _has_inodes
        ).items():
            last = mrows[-1]
            if _column(last, "read_only"):
                continue
            total, used = last["inodes_total"], last["inodes_used"]
            used_pct = used / total * 100.0
            forecast, _ = _forecast(
                mrows, window, "inodes_used", float(total), self.min_trend_hours
            )
            if forecast is not None and forecast.one_step:
                forecast = None
            days_left = forecast.days_left if forecast else None
            by_level = used_pct >= self.warning_pct
            by_trend = days_left is not None and days_left <= self.warning_days
            if not (by_level or by_trend):
                continue

            critical = used_pct >= self.critical_pct or (
                days_left is not None and days_left <= self.critical_days
            )
            capacity = usable_bytes(last) if _has_bytes(last) else 0
            bytes_pct = last["used"] / capacity * 100.0 if capacity > 0 else None
            shown_pct = _shown_pct(used_pct, self.warning_pct, self.critical_pct)
            evidence = {
                "mountpoint": mountpoint,
                "also_mounted_at": also_at,
                "inodes_used": used,
                "inodes_total": total,
                "used_pct": shown_pct,
                "bytes_used_pct": (
                    _shown_pct(bytes_pct, *self._bytes_levels)
                    if bytes_pct is not None
                    else None
                ),
                "days_left": days_left,
                "recent_hours": forecast.recent_hours if forecast else None,
                "warning_pct": self.warning_pct,
            }
            summary = (
                f"{mountpoint}: inode 使用率 {shown_pct:.1f}%"
                + (
                    f" (約 {days_left:.1f}日で枯渇{_recent(forecast)})"
                    if forecast is not None
                    else ""
                )
                + _also(also_at)
            )
            findings.append(
                Finding(
                    rule_id=self.rule_id,
                    severity=Severity.CRITICAL if critical else Severity.WARNING,
                    subject=mountpoint,
                    summary=summary,
                    evidence=evidence,
                    detected_at=(window.start_ts, window.end_ts),
                    # A measured level is certain; a trend-only hit is a forecast.
                    confidence=Confidence.HIGH if by_level else Confidence.MEDIUM,
                )
            )
        return findings

    def pending_parts(self, store: "Storage", window: Window) -> list[SkippedRule]:
        """The mounts whose inode forecast waits for more recording."""
        mounts = _current_filesystems(store, window, _has_inodes)
        return _forecast_pending(self, mounts, window)

    def coverage_notes(self, store: "Storage", window: Window) -> tuple[str, ...]:
        """The mounts whose inode growth is one step, so no forecast was judged."""
        mounts = _current_filesystems(store, window, _has_inodes)
        stepped = _one_step_mounts(
            self, mounts, window, "inodes_used", lambda r: float(r["inodes_total"])
        )
        return _one_step_notes(self.rule_id, "inode 使用数", stepped)

    def judged_subjects(self, store: "Storage", window: Window) -> Optional[set[str]]:
        """The mounts whose inodes were counted, less those that grew in one step."""
        mounts = _current_filesystems(store, window, _has_inodes)
        stepped = _one_step_mounts(
            self, mounts, window, "inodes_used", lambda r: float(r["inodes_total"])
        )
        return _mount_points(mounts, stepped)


# ---------------------------------------------------------------------------
# FS-READONLY-01
# ---------------------------------------------------------------------------


@register
class FsReadOnlyRule(Rule):
    """Detect a filesystem that switched to read-only while recording.

    A switch before the window counts too while the mount stays read-only to the
    end of it: every row tells the state, the rows before the window tell since
    when.  One that was writable again in the window is over.

    ext4/xfs remount themselves read-only (``errors=remount-ro``) when they
    hit an I/O or metadata error — every later write then fails although the
    disk is not full.  A rw→ro transition of one filesystem is reported as
    CRITICAL (a write-protected card mounted where a stick was is not one); a
    root filesystem that is read-only for the whole window as WARNING (other
    always-read-only mounts are assumed intentional).
    """

    rule_id = "FS-READONLY-01"
    category = "io_disk"
    title = "ファイルシステムの読み取り専用化"
    default_severity = Severity.CRITICAL
    min_observation_hours = 0.0
    requires_schema = ("disk_samples.read_only",)
    requires_rows = ("disk_samples", "disk_samples.read_only")
    what = "disk_samples の read_only フラグが記録中に 0→1 へ変わったマウントを検出する"
    why = (
        "ファイルシステムはエラーを検出すると自動的に読み取り専用で再マウントされる。"
        "容量に空きがあっても以後の書き込みがすべて失敗する"
    )
    manual_commands = [
        "grep ' ro,' /proc/mounts",
        "journalctl -k -b all | grep -iE 'remount|EXT4-fs error|I/O error'",
    ]

    def judged_subjects(self, store: "Storage", window: Window) -> Optional[set[str]]:
        """The mounts that were writable when last recorded.

        One that is read-only without a finding may be meant to be so, or may
        have switched before the recording began.
        """
        rows = store.rows("disk_samples", since=window.start_ts, until=window.end_ts)
        last = {
            row["mountpoint"]: row["read_only"]
            for row in rows
            if row["read_only"] is not None
        }
        return {mount for mount, read_only in last.items() if not read_only}

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run FS-READONLY-01 against the observation window."""
        rows = store.rows("disk_samples", since=window.start_ts, until=window.end_ts)

        flags: dict[str, list] = {}
        for row in rows:
            if row["read_only"] is not None:
                flags.setdefault(row["mountpoint"], []).append(row)

        findings: list[Finding] = []
        for mountpoint, series in flags.items():
            still_ro = bool(series[-1]["read_only"])
            never_writable = all(r["read_only"] for r in series)
            if never_writable:
                earlier = store.rows(
                    "disk_samples",
                    until=window.start_ts,
                    where="mountpoint = ? AND read_only IS NOT NULL",
                    params=(mountpoint,),
                )
                series = _one_filesystem([*earlier, *series])
            switches = [
                cur["ts"]
                for prev, cur in zip(series, series[1:])
                if not prev["read_only"]
                and cur["read_only"]
                and _same_size(prev["total"], cur["total"])
                and not _other_uuid(_column(prev, "fs_uuid"), _column(cur, "fs_uuid"))
            ]
            switched_at = None
            if switches:
                severity, confidence = Severity.CRITICAL, Confidence.HIGH
                if never_writable:
                    switched_at = switches[-1]
                    summary = (
                        f"{mountpoint}: {local_minute(switched_at)} に読み取り専用へ"
                        "切り替わり、そのままです"
                    )
                else:
                    switched_at = switches[0]
                    summary = f"{mountpoint}: 記録中に読み取り専用へ切り替わりました"
            elif never_writable and mountpoint == "/":
                severity, confidence = Severity.WARNING, Confidence.MEDIUM
                summary = "/: ルートファイルシステムが読み取り専用で稼働しています"
            else:
                continue
            findings.append(
                Finding(
                    rule_id=self.rule_id,
                    severity=severity,
                    subject=mountpoint,
                    summary=summary,
                    evidence={
                        "mountpoint": mountpoint,
                        "switched_at": switched_at,
                        "still_read_only": still_ro,
                    },
                    detected_at=(switched_at or window.start_ts, window.end_ts),
                    confidence=confidence,
                )
            )
        return findings
