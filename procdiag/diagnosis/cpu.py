"""CPU diagnostic rules.

Currently implements:

- **CPU-PERIODIC-01**: Detect periodically recurring CPU spikes using
  ``trend.detect_periodicity`` on ``spike_events`` timestamps, in host local
  time.  Fires INFO when a daily or hourly schedule is found, escalating to
  WARNING when it recurred in many days (hours).

- **CPU-SINGLECORE-01**: Detect a core that stays full for ≥ 15 minutes, in two
  ways.  One process used about one core all along, whatever else ran
  (``proc_rollup_1m``).  Or the busiest core was at ≥ 95% while the rest of the
  CPU was quiet (total CPU below ``avg_pct_max``, raised on a host recorded with
  fewer than 4 CPUs), a minute counting when that held for half of it, judged
  per second from ``sys_samples``.  Minutes only the rollups cover are not
  judged.  Names the process and appends a py-spy suggestion for Python.

- **CPU-SATURATION-01**: Detect system-wide CPU pressure — sustained episodes
  where ``psi_cpu_some10`` > 20 for ≥ 15 consecutive minutes, a minute counting
  when that held for half of it.  Collects top offending processes from
  ``spike_events.top_processes`` during the episode and fires WARNING.  PSI
  columns absent (all None) → silent.

Design doc reference: §6.2 CPU-PERIODIC-01 / CPU-SINGLECORE-01 / CPU-SATURATION-01.
"""

from __future__ import annotations

from bisect import bisect_left
from collections import Counter
from collections.abc import Hashable, Iterable, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple, Optional

from ..core import (
    Capability,
    Confidence,
    Finding,
    Rule,
    Severity,
    Window,
    register,
)
from ..spikes import culprits
from .episodes import MINUTE, minutes_range, sustained_minutes
from .trend import detect_periodicity, proc_label, script_label, script_path

if TYPE_CHECKING:
    from ..storage import Storage

# ``avg_pct_max`` leaves room for one pinned core plus other work on a host of
# at least this many CPUs; fewer CPUs make the pinned core a bigger share, and
# the limit rises by the difference.
_CPU_SINGLECORE_REFERENCE_CPUS: int = 4


# ---------------------------------------------------------------------------
# CPU-PERIODIC-01
# ---------------------------------------------------------------------------


@register
class CpuPeriodicRule(Rule):
    """Detect periodic CPU spike patterns in spike_events.

    Collects timestamps of cpu trigger events and calls
    ``detect_periodicity`` to find daily or hourly recurrence.
    """

    rule_id = "CPU-PERIODIC-01"
    category = "cpu"
    title = "周期的 CPU スパイク"
    default_severity = Severity.INFO
    min_observation_hours = 0.0  # periodicity detection needs calendar span
    requires_schema = ("spike_events",)
    what = (
        "spike_events を負荷のまとまりごとに始まりの時刻 (ホストのローカル時刻) にまとめ、"
        "記録した日 (時間) の半分以上で同じ時刻 (既定 ±2分) に始まり、"
        "でたらめな時刻なら 1% 未満でしか起きない揃い方のときに日次・時次の周期とする。"
        "偶然の確率は、その時刻の前後 1 時間と全体のうち負荷の始まりがいちばん多い頻度で見積もる"
    )
    why = (
        "定時タスク(cron/systemd timer)の競合は周期的なスパイクとして現れる。"
        "周期が判明すれば cron 設定との突合でタスクを特定できる"
    )
    manual_commands = [
        "crontab -l",
        "systemctl list-timers --all",
    ]

    tol_sec: float = 120.0
    min_events: int = 3
    warning_count: int = 5

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run CPU-PERIODIC-01 against the observation window."""
        # Not "storm": it stands for many triggers of any type, so nightly I/O
        # pressure ends in one too.  A storm of CPU triggers starts with cpu rows.
        rows = store.rows(
            "spike_events",
            since=window.start_ts,
            until=window.end_ts,
            where="trigger_type = 'cpu'",
        )
        if not rows:
            return []

        timestamps = [float(row["ts"]) for row in rows]
        recorded = [
            row["ts_min"]
            for row in store.rows(
                "sys_rollup_1m", since=window.start_ts, until=window.end_ts
            )
        ] or [
            window.start_ts + 60.0 * i for i in range(int(window.span_hours * 60) + 1)
        ]

        period = detect_periodicity(
            timestamps,
            tol_sec=self.tol_sec,
            min_events=self.min_events,
            recorded_minutes=recorded,
        )
        if period is None:
            return []

        severity = (
            Severity.WARNING if period.count >= self.warning_count else Severity.INFO
        )

        evidence = {
            "period_kind": period.kind,
            "anchor": period.anchor,
            "count": period.count,
            "cycles": period.cycles,
            "chance": period.chance,
            "event_count": len(timestamps),
            "tol_sec": period.tol_sec,
            "tol_minutes": period.tol_sec / 60.0,
            "trigger_type": "cpu",
        }

        kind_label = "日次" if period.kind == "daily" else "時次"
        summary = f"{kind_label}周期スパイク ({period.anchor} 頃、{period.count}回観測)"

        confidence = Confidence.HIGH if period.count >= 7 else Confidence.MEDIUM

        return [
            Finding(
                rule_id=self.rule_id,
                severity=severity,
                subject=f"cpu_spike/{period.kind}",
                summary=summary,
                evidence=evidence,
                detected_at=(window.start_ts, window.end_ts),
                confidence=confidence,
            )
        ]


# ---------------------------------------------------------------------------
# CPU-SINGLECORE-01
# ---------------------------------------------------------------------------


# A program whose processes together use more than this much CPU (100 = one core)
# spreads its work over several cores: a pool of workers, a parallel build.
_ONE_CORE_PROGRAM_MAX_PCT = 150.0
# A process that keeps a core busy may miss a minute: a slower scan (the
# automatic throttle) skipped it, or something else took the core.
_PINNED_MAX_STEP = 2 * MINUTE
_PINNED_SHARE = 0.9
_RUNS_SHOWN = 5


class _Run(NamedTuple):
    """One process that used about one core from ``start`` to ``end`` (minutes)."""

    proc_id: int
    pid: int
    start: float
    end: float
    cpu: float  # mean of its minutes at or above the limit

    @property
    def minutes(self) -> int:
        return _duration_minutes(self.start, self.end)


class _Busy(NamedTuple):
    """A process and the CPU it used in some minutes, in core-% summed over them."""

    proc_id: int
    pid: Optional[int]
    used: float


_Span = tuple[float, float]  # first and last minute, both included


def _duration_minutes(start: float, end: float) -> int:
    """Length of the minutes *start* to *end*, both included."""
    return round((end - start) / MINUTE) + 1


def _union(spans: Iterable[_Span]) -> list[_Span]:
    """*spans* in time order, those that touch or overlap joined."""
    joined: list[_Span] = []
    for start, end in sorted(spans):
        if joined and start <= joined[-1][1] + MINUTE:
            joined[-1] = (joined[-1][0], max(joined[-1][1], end))
        else:
            joined.append((start, end))
    return joined


class _Programs:
    """Which processes are the same program.

    ``proc_id`` is one command line.  Runs of one script with other arguments
    are one program too; without a script file to go by, the command line is.
    """

    def __init__(self, identities: dict) -> None:
        self._identities = identities

    def key(self, proc_id: int) -> Hashable:
        identity = self._identities.get(proc_id)
        path = script_path(identity.cmdline) if identity else None
        return (identity.name, path) if path else proc_id

    def label(self, proc_id: int, pid: Optional[int]) -> str:
        identity = self._identities.get(proc_id)
        if identity is None:
            return proc_label(f"proc_{proc_id}", None, pid)
        return proc_label(identity.name, script_label(identity.cmdline), pid)


@register
class CpuSinglecoreRule(Rule):
    """Detect a core that one process, or one after another, keeps full.

    A process that uses about one core for ``min_consecutive_minutes`` is
    reported whatever the other cores do: a runaway loop stays one when a build
    or a backup starts beside it.  A program that spreads over several cores is
    not, and neither is a parallel build of short processes.

    A program is reported once: its runs (a series of jobs, or several side by
    side) are listed in one finding, and so are the times below in which it used
    the most CPU.  Only a run that is long enough by itself counts as a run.

    Without such a process, a minute is saturated when, for half of it, the
    busiest core was at ≥ 95% and the total CPU was below the ceiling, judged per
    second from ``sys_samples``.  ``sys_rollup_1m`` keeps the busiest core of the
    single busiest second and the minute's average, so it cannot tell one busy
    second from a sustained minute; minutes only the rollup covers are not judged
    (the rule is listed as evaluated on the raw part only).
    """

    rule_id = "CPU-SINGLECORE-01"
    category = "cpu"
    title = "シングルコア飽和"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0
    requires_rows = ("sys_samples",)
    what = (
        "1 つのプロセスが約 1 コア分 (90% 以上) の CPU を 15分以上使い続けたら、ほかの負荷が"
        "あっても検出する (複数のプロセスやスレッドで合計 1.5 コアを超えて使うプログラムは除く)。"
        "そのようなプロセスが無くても、"
        "最も忙しいコアが 95% 以上で CPU 全体が cpu_avg 未満 (50%。記録した CPU 数が"
        "4 個より少ないホストでは、1 コア分が占める割合の違いだけ引き上げる) の秒が"
        "1 分の半分以上を占める分が 15分以上連続したら、プロセスを突合する。"
        "生データ (sys_samples) の無い時間帯は判定しない"
    )
    why = (
        "シングルコア飽和はマルチコアシステムで見落とされやすい。"
        "CPU全体が低くてもシングルコアが詰まると特定スレッドの応答が悪化する。"
        "無限ループに入ったプログラムも、1 コアを使い続ける形で現れる"
    )
    manual_commands = [
        "top -H",
        "ps -eLf | sort -k3 -rn | head -20",
    ]

    core_pct_threshold: float = 95.0
    avg_pct_max: float = 50.0
    process_pct_threshold: float = 90.0
    min_consecutive_minutes: int = 15

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run CPU-SINGLECORE-01 against the observation window."""
        raw_rows = store.rows(
            "sys_samples",
            since=window.start_ts,
            until=window.end_ts,
        )
        if not raw_rows:
            return []

        ncpu = _recorded_cpu_count(store)
        if ncpu == 1:
            return []
        avg_limit = self.avg_pct_max
        if ncpu:
            avg_limit += max(0.0, 100.0 / ncpu - 100.0 / _CPU_SINGLECORE_REFERENCE_CPUS)

        quiet = sustained_minutes(
            [
                (
                    row["ts"],
                    row["cpu_max_core"] is not None
                    and row["cpu_total"] is not None
                    and row["cpu_max_core"] >= self.core_pct_threshold
                    and row["cpu_total"] < avg_limit,
                )
                for row in raw_rows
            ],
            min_minutes=self.min_consecutive_minutes,
        )
        runs = self._runs(store, raw_rows[0]["ts"], raw_rows[-1]["ts"])
        long_runs = [r for r in runs if r.minutes >= self.min_consecutive_minutes]
        if not quiet and not long_runs:
            return []
        programs = _Programs(store.proc_identities())

        # program -> the quiet times in which one of its processes led
        found: dict[Hashable, list[_Span]] = {
            programs.key(run.proc_id): []
            for run in long_runs
            if self._fills_one_core(store, run)
        }
        pinned = set(found)
        for span in quiet:
            busiest = _busiest(store.proc_cpu_used(*span), programs)
            key = programs.key(busiest[0].proc_id) if busiest else ("unknown", span)
            found.setdefault(key, []).append(span)

        findings = []
        for key, spans in found.items():
            if key in pinned:
                own = [r for r in long_runs if programs.key(r.proc_id) == key]
            else:
                # One rolled-up minute may be a job of a few seconds.
                own = [
                    r
                    for r in runs
                    if r.minutes >= 2
                    and programs.key(r.proc_id) == key
                    and any(r.start <= end and start <= r.end for start, end in spans)
                ]
            own.sort(key=lambda r: (-r.minutes, r.start))
            findings.append(
                self._finding(
                    store, raw_rows, key, own, spans, key in pinned, programs, avg_limit
                )
            )
        findings.sort(key=lambda f: f.detected_at)
        if ncpu:
            for finding in findings:
                finding.evidence["cpu_count"] = ncpu
        return findings

    def _runs(self, store: "Storage", since: float, until: float) -> list[_Run]:
        """Every time a process kept about one core busy, however short."""
        hot: dict[tuple[int, int], list[tuple[float, float]]] = {}
        for row in store.rows(
            "proc_rollup_1m",
            since=since // MINUTE * MINUTE,
            until=until,
            where="cpu_avg >= ? AND cpu_avg <= ?",
            params=(self.process_pct_threshold, _ONE_CORE_PROGRAM_MAX_PCT),
        ):
            if row["pid"] is not None:  # NULL: every process of a program at once
                hot.setdefault((row["proc_id"], row["pid"]), []).append(
                    (row["ts_min"], row["cpu_avg"])
                )

        runs: list[_Run] = []
        for (proc_id, pid), minutes in hot.items():
            begin = 0
            for i in range(1, len(minutes) + 1):
                if (
                    i < len(minutes)
                    and minutes[i][0] - minutes[i - 1][0] <= _PINNED_MAX_STEP
                ):
                    continue
                count = i - begin
                cpu = sum(used for _, used in minutes[begin:i]) / count
                run = _Run(proc_id, pid, minutes[begin][0], minutes[i - 1][0], cpu)
                if count >= _PINNED_SHARE * run.minutes:
                    runs.append(run)
                begin = i
        return runs

    @staticmethod
    def _fills_one_core(store: "Storage", run: _Run) -> bool:
        """Whether *run* is the work of its program, not one worker of a pool."""
        used = store.proc_cpu_used(run.start, run.end)
        program = sum(cpu for (p, _), cpu in used.items() if p == run.proc_id)
        return program <= _ONE_CORE_PROGRAM_MAX_PCT * run.minutes

    def _finding(
        self,
        store: "Storage",
        raw_rows: list,
        key: Hashable,
        runs: list[_Run],
        quiet: list[_Span],
        pinned: bool,
        programs: _Programs,
        avg_limit: float,
    ) -> Finding:
        """One program's finding.  *runs* are its own, the longest first."""
        run_spans = [(r.start, r.end) for r in runs] if pinned else []
        covered = _union(run_spans + quiet)
        used: Counter[tuple[int, Optional[int]]] = Counter()
        for span in covered:
            used.update(store.proc_cpu_used(*span))
        busiest = _busiest(used, programs)
        busiest.sort(key=lambda p: programs.key(p.proc_id) != key)
        if pinned:
            busiest[0] = _Busy(runs[0].proc_id, runs[0].pid, 0.0)
        names = [store.proc_name(p.proc_id) for p in busiest[:5]]
        labels = [programs.label(p.proc_id, p.pid) for p in busiest[:5]]

        cores: list[float] = []
        totals: list[float] = []
        for start, end in _union(run_spans) if pinned else quiet:
            first = bisect_left(raw_rows, start, key=_row_ts)
            last = bisect_left(raw_rows, end + MINUTE, key=_row_ts)
            for row in raw_rows[first:last]:
                if row["cpu_max_core"] is not None:
                    cores.append(row["cpu_max_core"])
                if row["cpu_total"] is not None:
                    totals.append(row["cpu_total"])
        core_max_val = max(cores, default=self.core_pct_threshold)
        cpu_avg_val = sum(totals) / len(totals) if totals else 0.0
        longest_quiet = max((_duration_minutes(*span) for span in quiet), default=0)
        duration_minutes = runs[0].minutes if pinned else longest_quiet

        evidence = {
            "core_max_pct": round(core_max_val, 1),
            "cpu_avg_pct": round(cpu_avg_val, 1),
            "core_pct_threshold": self.core_pct_threshold,
            "cpu_avg_limit_pct": round(avg_limit, 1),
            "duration_minutes": duration_minutes,
            "top_processes": names,
            "top_labels": labels,
            "has_python_process": any("python" in name.lower() for name in names),
            "episode_start": covered[0][0],
            "episode_end": covered[-1][1],
        }
        if runs:
            evidence["process_pct_threshold"] = self.process_pct_threshold
            evidence["process_count"] = len({(r.proc_id, r.pid) for r in runs})
            evidence["run_count"] = len(runs)
            evidence["run_minutes"] = [runs[-1].minutes, runs[0].minutes]
            evidence["runs"] = [
                {"pid": r.pid, "start": r.start, "minutes": r.minutes}
                for r in runs[:_RUNS_SHOWN]
            ]
        if pinned:
            evidence["pid"] = runs[0].pid
            evidence["process_cpu_pct"] = round(
                sum(r.cpu * r.minutes for r in runs) / sum(r.minutes for r in runs), 1
            )
            # A run and the quiet time around it start and end a minute apart.
            wider = [
                _duration_minutes(start, end)
                for start, end in quiet
                if not any(
                    r.start - MINUTE <= start and end <= r.end + MINUTE for r in runs
                )
            ]
            if wider:
                evidence["core_full_minutes"] = max(wider)
            if len(runs) == 1:
                summary = (
                    f"{labels[0]}: CPU 1 コア分を使い続けている"
                    f" ({duration_minutes}分継続, cpu_avg={cpu_avg_val:.1f}%)"
                )
            else:
                labels[0] = programs.label(runs[0].proc_id, None)
                pids = list(dict.fromkeys(str(r.pid) for r in runs))
                summary = (
                    f"{labels[0]}: CPU 1 コア分を使い続けたことが {len(runs)}回"
                    f" ({evidence['process_count']}プロセス,"
                    f" 1 回 {minutes_range(evidence['run_minutes'])},"
                    f" PID {', '.join(pids[:_RUNS_SHOWN])}"
                    + (" ほか" if len(pids) > _RUNS_SHOWN else "")
                    + ")"
                )
        else:
            evidence["episode_count"] = len(quiet)
            others = evidence.get("process_count", 0) - 1
            summary = (
                f"シングルコア飽和: cpu_max_core={core_max_val:.0f}%"
                f", cpu_avg={cpu_avg_val:.1f}%"
                f", {duration_minutes}分継続"
                + (f" ({len(quiet)}回のうち最長)" if len(quiet) > 1 else "")
                + (f", 上位: {labels[0]}" if labels else "")
                + (f" ほか {others}プロセス" if others > 0 else "")
            )

        return Finding(
            rule_id=self.rule_id,
            severity=Severity.WARNING,
            subject=names[0] if names else "不明",
            summary=summary,
            evidence=evidence,
            detected_at=(covered[0][0], covered[-1][1]),
            confidence=(
                Confidence.HIGH
                if max(duration_minutes, longest_quiet) >= 30
                else Confidence.MEDIUM
            ),
        )


def _row_ts(row: Any) -> float:
    return row["ts"]


def _busiest(
    used: Mapping[tuple[int, Optional[int]], float], programs: _Programs
) -> list[_Busy]:
    """The busiest process of each program, from ``Storage.proc_cpu_used``.

    Ranked by the CPU of the whole time: a process that peaked once does not
    outrank one that was busy throughout.  A pool of workers is listed once,
    where its busiest process ranks.
    """
    top: dict[Hashable, _Busy] = {}
    for proc_id, pid in sorted(used, key=lambda p: used[p], reverse=True):
        top.setdefault(programs.key(proc_id), _Busy(proc_id, pid, used[proc_id, pid]))
    return list(top.values())


def _recorded_cpu_count(store: "Storage") -> int | None:
    """The CPU count the recorder wrote into ``meta``; None when it did not.

    Recordings made before the count was written have none, and the rule then
    keeps ``avg_pct_max`` as it is: a count guessed from the samples can fall
    short on a busy host and loosen the limit.
    """
    text = store.meta().get("cpu_count", "")
    if not (text.isascii() and text.isdigit()):  # int() takes " 2 " and "+2"
        return None
    count = int(text)
    return count if count >= 1 else None


# ---------------------------------------------------------------------------
# CPU-SATURATION-01
# ---------------------------------------------------------------------------


@register
class CpuSaturationRule(Rule):
    """Detect sustained system-wide CPU pressure via PSI.

    Scans ``sys_samples`` for consecutive minutes where ``psi_cpu_some10``
    exceeded the threshold (default 20%) for at least half of the minute, then
    cross-references ``spike_events`` during those episodes to collect top
    offending processes.  Fires WARNING when a sustained episode (≥ 15 min) is
    found.

    PSI columns absent from the DB (all None) → silent (no false positives on
    kernels that do not expose PSI).
    """

    rule_id = "CPU-SATURATION-01"
    category = "cpu"
    title = "CPU 飽和 (PSI)"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0
    requires_rows = ("sys_samples", "sys_samples.psi_cpu_some10")
    requires_observed = (Capability.PSI,)
    what = (
        "sys_samples の psi_cpu_some10 が閾値を超えていた秒が 1 分の半分以上を占める分を数え、"
        "15分以上連続したら spike_events の top_processes から犯人プロセスを集計して列挙する"
    )
    why = (
        "PSI の some10 は少なくとも1タスクが CPU 待ちであった割合。"
        "20% 超が15分継続すると体感遅延が確実に発生している"
    )
    manual_commands = [
        "cat /proc/pressure/cpu",
        "top -b -n 1 | head -20",
        "ps -eo pid,ppid,cmd,%cpu --sort=-%cpu | head -20",
        "sar -u 1 10",
    ]

    psi_threshold: float = 20.0  # psi_cpu_some10 > this value
    min_consecutive_minutes: int = 15  # consecutive minutes required

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run CPU-SATURATION-01 against the observation window."""
        raw_rows = store.rows(
            "sys_samples",
            since=window.start_ts,
            until=window.end_ts,
        )
        saturated_episodes = sustained_minutes(
            [
                (
                    row["ts"],
                    row["psi_cpu_some10"] is not None
                    and row["psi_cpu_some10"] > self.psi_threshold,
                )
                for row in raw_rows
            ],
            min_minutes=self.min_consecutive_minutes,
        )

        if not saturated_episodes:
            return []

        findings: list[Finding] = []

        for ep_start, ep_end in saturated_episodes:
            # Collect top processes from spike_events during the episode.
            spike_rows = store.rows(
                "spike_events",
                since=ep_start,
                until=ep_end + MINUTE,
            )

            # Rank programs by the CPU they used at the spikes, not by how often
            # they were listed: several idle processes of one name are listed
            # more often than the one that fills the CPU.
            cpu_by_name: dict[str, float] = {}
            for row in spike_rows:
                for culprit in culprits(row["top_processes"], store):
                    name = culprit["name"]
                    used = culprit["cpu_pct"] or 0.0
                    cpu_by_name[name] = cpu_by_name.get(name, 0.0) + used

            top_procs = sorted(cpu_by_name, key=lambda k: cpu_by_name[k], reverse=True)[
                :5
            ]

            # Duration and peak PSI for this episode.
            ep_rows = [r for r in raw_rows if ep_start <= r["ts"] < ep_end + MINUTE]
            peak_psi = max(
                (
                    r["psi_cpu_some10"]
                    for r in ep_rows
                    if r["psi_cpu_some10"] is not None
                ),
                default=self.psi_threshold,
            )
            duration_minutes = round((ep_end - ep_start) / 60.0) + 1

            subject = top_procs[0] if top_procs else "不明"

            evidence = {
                "psi_threshold": self.psi_threshold,
                "peak_psi_cpu_some10": round(peak_psi, 2),
                "duration_minutes": duration_minutes,
                "top_processes": top_procs,
                "episode_start": ep_start,
                "episode_end": ep_end,
                "spike_event_count": len(spike_rows),
            }

            summary = (
                f"CPU 飽和: psi_cpu_some10 最大 {peak_psi:.1f}%"
                f"、{duration_minutes}分継続"
                + (f"、上位: {subject}" if subject != "不明" else "")
            )

            findings.append(
                Finding(
                    rule_id=self.rule_id,
                    severity=Severity.WARNING,
                    subject=subject,
                    summary=summary,
                    evidence=evidence,
                    detected_at=(ep_start, ep_end),
                    confidence=(
                        Confidence.HIGH if duration_minutes >= 30 else Confidence.MEDIUM
                    ),
                )
            )

        return findings
