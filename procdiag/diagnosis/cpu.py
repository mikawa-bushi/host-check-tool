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

from typing import TYPE_CHECKING, NamedTuple, Optional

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
from .episodes import MINUTE, sustained_minutes
from .trend import detect_periodicity, proc_label, script_label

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


class _Pinned(NamedTuple):
    """One process that used about one core from ``start`` to ``end`` (minutes)."""

    proc_id: int
    pid: int
    start: float
    end: float


class _Busy(NamedTuple):
    """A process and the CPU it used in some minutes, in core-% summed over them."""

    proc_id: int
    pid: Optional[int]
    used: float


def _duration_minutes(start: float, end: float) -> int:
    """Length of the minutes *start* to *end*, both included."""
    return round((end - start) / MINUTE) + 1


@register
class CpuSinglecoreRule(Rule):
    """Detect a core that one process, or one after another, keeps full.

    A process that uses about one core for ``min_consecutive_minutes`` is
    reported whatever the other cores do: a runaway loop stays one when a build
    or a backup starts beside it.  A program that spreads over several cores is
    not, and neither is a parallel build of short processes.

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
        pinned = self._pinned(store, raw_rows[0]["ts"], raw_rows[-1]["ts"])

        # (start, end, what kept the core full, the busiest processes)
        episodes: list[tuple[float, float, Optional[_Pinned], list[_Busy]]] = []
        for start, end in quiet:
            busiest = _busiest(store.proc_cpu_used(start, end))
            for i, run in enumerate(pinned):
                if (
                    busiest
                    and run.proc_id == busiest[0].proc_id
                    and run.start <= end
                    and start <= run.end
                ):
                    # The same thing seen twice: one episode, as long as both.
                    pinned[i] = run._replace(
                        start=min(run.start, start), end=max(run.end, end)
                    )
                    break
            else:
                episodes.append((start, end, None, busiest))
        for run in pinned:
            busiest = _busiest(store.proc_cpu_used(run.start, run.end))
            busiest.sort(key=lambda p: p.proc_id != run.proc_id)
            episodes.append((run.start, run.end, run, busiest))
        episodes.sort(key=lambda episode: episode[:2])

        identities = store.proc_identities() if episodes else {}
        return [
            self._finding(store, raw_rows, episode, identities, avg_limit, ncpu)
            for episode in episodes
        ]

    def _pinned(self, store: "Storage", since: float, until: float) -> list[_Pinned]:
        """The processes that kept about one core busy for long enough."""
        hot: dict[tuple[int, int], list[float]] = {}
        for row in store.rows(
            "proc_rollup_1m",
            since=since // MINUTE * MINUTE,
            until=until,
            where="cpu_avg >= ? AND cpu_avg <= ?",
            params=(self.process_pct_threshold, _ONE_CORE_PROGRAM_MAX_PCT),
        ):
            if row["pid"] is not None:  # NULL: every process of a program at once
                hot.setdefault((row["proc_id"], row["pid"]), []).append(row["ts_min"])

        runs: list[_Pinned] = []
        for (proc_id, pid), minutes in hot.items():
            begin = 0
            for i in range(1, len(minutes) + 1):
                if i < len(minutes) and minutes[i] - minutes[i - 1] <= _PINNED_MAX_STEP:
                    continue
                run = _Pinned(proc_id, pid, minutes[begin], minutes[i - 1])
                length = _duration_minutes(run.start, run.end)
                if (
                    length >= self.min_consecutive_minutes
                    and i - begin >= _PINNED_SHARE * length
                ):
                    used = store.proc_cpu_used(run.start, run.end)
                    program = sum(cpu for (p, _), cpu in used.items() if p == proc_id)
                    if program <= _ONE_CORE_PROGRAM_MAX_PCT * length:
                        runs.append(run)
                begin = i
        return runs

    def _finding(
        self,
        store: "Storage",
        raw_rows: list,
        episode: tuple[float, float, Optional[_Pinned], list[_Busy]],
        identities: dict,
        avg_limit: float,
        ncpu: Optional[int],
    ) -> Finding:
        ep_start, ep_end, pinned, busiest = episode
        names: list[str] = []
        labels: list[str] = []
        for process in busiest[:5]:
            name = store.proc_name(process.proc_id)
            identity = identities.get(process.proc_id)
            script = script_label(identity.cmdline) if identity else None
            names.append(name)
            labels.append(proc_label(name, script, process.pid))

        ep_rows = [r for r in raw_rows if ep_start <= r["ts"] < ep_end + MINUTE]
        cores = [r["cpu_max_core"] for r in ep_rows if r["cpu_max_core"] is not None]
        totals = [r["cpu_total"] for r in ep_rows if r["cpu_total"] is not None]
        core_max_val = max(cores, default=self.core_pct_threshold)
        cpu_avg_val = sum(totals) / len(totals) if totals else 0.0
        duration_minutes = _duration_minutes(ep_start, ep_end)

        evidence = {
            "core_max_pct": round(core_max_val, 1),
            "cpu_avg_pct": round(cpu_avg_val, 1),
            "cpu_avg_limit_pct": round(avg_limit, 1),
            "duration_minutes": duration_minutes,
            "top_processes": names,
            "top_labels": labels,
            "has_python_process": any("python" in name.lower() for name in names),
            "episode_start": ep_start,
            "episode_end": ep_end,
        }
        if ncpu:
            evidence["cpu_count"] = ncpu
        if pinned:
            evidence["pid"] = busiest[0].pid
            evidence["process_cpu_pct"] = round(busiest[0].used / duration_minutes, 1)
            evidence["process_pct_threshold"] = self.process_pct_threshold
            summary = (
                f"{labels[0]}: CPU 1 コア分を使い続けている"
                f" ({duration_minutes}分継続, cpu_avg={cpu_avg_val:.1f}%)"
            )
        else:
            summary = (
                f"シングルコア飽和: cpu_max_core={core_max_val:.0f}%"
                f", cpu_avg={cpu_avg_val:.1f}%"
                f", {duration_minutes}分継続"
                + (f", 上位: {labels[0]}" if labels else "")
            )

        return Finding(
            rule_id=self.rule_id,
            severity=Severity.WARNING,
            subject=names[0] if names else "不明",
            summary=summary,
            evidence=evidence,
            detected_at=(ep_start, ep_end),
            confidence=Confidence.HIGH if duration_minutes >= 30 else Confidence.MEDIUM,
        )


def _busiest(used: dict[tuple[int, Optional[int]], float]) -> list[_Busy]:
    """The busiest process of each program, from ``Storage.proc_cpu_used``.

    Ranked by the CPU of the whole time: a process that peaked once does not
    outrank one that was busy throughout.  A pool of workers is listed once,
    where its busiest process ranks.
    """
    top: dict[int, _Busy] = {}
    for proc_id, pid in sorted(used, key=lambda p: used[p], reverse=True):
        top.setdefault(proc_id, _Busy(proc_id, pid, used[proc_id, pid]))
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
