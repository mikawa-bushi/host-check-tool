"""Leak diagnostic rules: FD-LEAK-01, THREAD-LEAK-01, ZOMBIE-01.

This module implements three rules that detect resource leaks and zombie
process accumulation.

- **FD-LEAK-01**: Detect file-descriptor count growing monotonically per
  process, using linear regression on ``proc_rollup_1m.fds_max``.  Mirrors
  the MEM-LEAK-01 pattern from ``memory.py`` exactly.

- **THREAD-LEAK-01**: Detect thread count growing monotonically per process,
  using linear regression on ``proc_rollup_1m.threads_max``.

- **ZOMBIE-01**: Detect zombie process accumulation by fitting a trend to the
  per-scan zombie count in ``proc_counts`` (schema v4, from the real process
  state).  DBs recorded before v4 fall back to approximating zombies as
  ``proc_samples`` rows with ``cpu_pct=0``, ``rss=0`` and at most one thread
  (what a zombie reads as; kernel threads read the same), reported at
  ``confidence=LOW``.

Design doc reference: §6.2 FD-LEAK-01 / THREAD-LEAK-01 / ZOMBIE-01.
"""

from __future__ import annotations

import socket
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from ..core import (
    Confidence,
    Finding,
    Headline,
    MeasuredRule,
    Observation,
    Severity,
    Window,
    register,
)
from .trend import (
    ProcessTrendRule,
    ProcInstance,
    TrendFit,
    confidence_from_fit,
    days_until,
    fit_linear,
    fit_shortfall_hours,
    observed_fit,
    proc_details,
    proc_label,
)

if TYPE_CHECKING:
    from ..storage import Storage

# Common FD soft/hard limits used for "days to limit" estimates when the
# process's real RLIMIT_NOFILE was not recorded (other users' processes when
# recording non-root, or a DB from before schema v4).
_FD_SOFT_LIMIT_DEFAULT: int = 1024
_FD_HARD_LIMIT_DEFAULT: int = 4096

# A process is at its soft limit from this share of it on: one that closes a file
# now and then to go on is as stuck.  More than the limit means that it raised the
# limit after it was read.  A process that may open only a few files set that limit
# itself, as a sandbox, when it had opened all it needs.
_FD_LIMIT_SHARE: float = 0.99
_FD_SANDBOX_LIMIT: int = 64

# System-wide thread limit.  It is not recorded, so it is only read when the
# check runs on the host that made the recording.
_THREADS_MAX_PATH = Path("/proc/sys/kernel/threads-max")


# ---------------------------------------------------------------------------
# FD-LEAK-01
# ---------------------------------------------------------------------------


def _at_fd_limit(fds: float, soft: Optional[int]) -> bool:
    return (
        soft is not None
        and soft > _FD_SANDBOX_LIMIT
        and soft * _FD_LIMIT_SHARE <= fds <= soft
    )


@register
class FdLeakRule(ProcessTrendRule, MeasuredRule):
    """Detect per-process FD leaks via linear regression on fds_max rollups.

    Queries ``proc_rollup_1m`` for each registered process, fits a line to
    the ``fds_max`` time series, and fires WARNING when the slope and R² both
    exceed their thresholds.  Evidence includes estimated days until the
    process hits the default soft (1024) and hard (4096) FD limits as a
    rough guide; users are encouraged to verify the actual limit with
    ``cat /proc/<pid>/limits``.

    A process last seen at its recorded soft limit is CRITICAL whatever the line:
    it can open nothing more, and its count stays flat from then on.  For the same
    reason the rows at the limit say nothing about the growth and are left out of
    the line, so that the leak still shows once the program was restarted.
    """

    rule_id = "FD-LEAK-01"
    category = "leak"
    title = "ファイルディスクリプタリーク疑い"
    default_severity = Severity.WARNING
    min_observation_hours = 6.0
    requires_rows = ("proc_rollup_1m",)
    headline = Headline("FD 増加率", "/h", threshold="slope_warning_fd_h")
    what = "proc_rollup_1m の fds_max に線形回帰をかけ、増加傾向と R² で判定する"
    why = (
        "FD リークは open() のクローズ忘れによる単調増加として現れる。"
        "R² が min_r2 以上であることは、偶発的なスパイクでなく持続的増加であることを担保する"
    )
    manual_commands = [
        "ls /proc/<PID>/fd | wc -l",
        "cat /proc/<PID>/limits",
        "lsof -p <PID>",
    ]

    # Minimum slope (FDs/h) to emit an FD-LEAK-01 WARNING.
    slope_warning_fd_h: float = 0.5

    _column = "fds_max"

    def _fit(
        self, store: "Storage", instance: ProcInstance, **how: Any
    ) -> Optional[TrendFit]:
        soft, _ = store.proc_fd_limits(instance.proc_id) or (None, None)
        peak = max(max(values) for _, (_, values) in instance.runs)
        if _at_fd_limit(peak, soft):
            growing = instance.below(soft * _FD_LIMIT_SHARE).fit(**how)
            if growing is not None:
                return growing
        return instance.fit(**how)

    def judge(
        self, store: "Storage", window: Window, obs: Observation
    ) -> Optional[Finding]:
        fit = observed_fit(obs)
        slope_fd_h = obs.value
        current_fds = obs.evidence["last_value"]
        limits = store.proc_fd_limits(obs.evidence["proc_id"])
        at_limit = limits is not None and _at_fd_limit(current_fds, limits[0])
        if not at_limit and (
            fit.r2 < self.min_r2 or slope_fd_h < self.slope_warning_fd_h
        ):
            return None

        process_name = obs.subject
        soft, hard = limits or (_FD_SOFT_LIMIT_DEFAULT, _FD_HARD_LIMIT_DEFAULT)
        days_to_soft_limit = days_until(current_fds, soft, slope_fd_h)
        days_to_hard_limit = (
            None if at_limit else days_until(current_fds, hard, slope_fd_h)
        )

        evidence = {
            **proc_details(obs),
            "slope_fd_per_h": slope_fd_h,
            "r2": fit.r2,
            "n": fit.n,
            "span_hours": fit.span_hours,
            "current_fds": current_fds,
            "days_to_soft_limit": days_to_soft_limit,
            "days_to_hard_limit": days_to_hard_limit,
            "fd_soft_limit": soft,
            "fd_hard_limit": hard,
            "fd_limit_source": "measured" if limits else "default",
            "at_limit": at_limit,
        }

        label = proc_label(process_name, obs.evidence["script"], obs.evidence["pid"])
        if at_limit:
            summary = (
                f"{label}: FD数 {current_fds:.0f} が上限 {soft} に達し、"
                "ファイルや接続を新しく開けません"
            )
        else:
            summary = (
                f"{label}: FD数 +{slope_fd_h:.1f}/h で単調増加"
                f" (R²={fit.r2:.2f}, {fit.span_hours:.1f}h観測)"
            )

        return Finding(
            rule_id=self.rule_id,
            severity=Severity.CRITICAL if at_limit else Severity.WARNING,
            subject=process_name,
            summary=summary,
            evidence=evidence,
            detected_at=(window.start_ts, window.end_ts),
            # The count and the limit are read, not estimated.
            confidence=(
                Confidence.HIGH
                if at_limit
                else confidence_from_fit(
                    fit, min_observation_hours=self.min_observation_hours
                )
            ),
        )


# ---------------------------------------------------------------------------
# THREAD-LEAK-01
# ---------------------------------------------------------------------------


def _host_threads_max(store: "Storage") -> Optional[int]:
    """This host's ``threads-max``, or None when it is not known.

    The limit is not part of the recording, so it is read at check time and
    only when the recording was made on this host (``meta.hostname``).
    """
    if store.meta().get("hostname") != socket.gethostname():
        return None
    try:
        return int(_THREADS_MAX_PATH.read_text().strip()) or None
    except (OSError, ValueError):
        return None


@register
class ThreadLeakRule(ProcessTrendRule, MeasuredRule):
    """Detect per-process thread leaks via linear regression on threads_max rollups.

    Queries ``proc_rollup_1m`` for each registered process, fits a line to
    the ``threads_max`` time series, and fires WARNING when the slope and R²
    both exceed their thresholds.
    """

    rule_id = "THREAD-LEAK-01"
    category = "leak"
    title = "スレッドリーク疑い"
    default_severity = Severity.WARNING
    min_observation_hours = 6.0
    requires_rows = ("proc_rollup_1m",)
    headline = Headline("スレッド増加率", "/h", threshold="slope_warning_h")
    what = "proc_rollup_1m の threads_max に線形回帰をかけ、増加傾向と R² で判定する"
    why = (
        "スレッドリークはスレッドの生成後に join/detach が漏れる典型的バグ。"
        "R² が min_r2 以上であることは、偶発的なスパイクでなく持続的増加であることを担保する"
    )
    manual_commands = [
        "cat /proc/<PID>/status | grep Threads",
        "pstack <PID>",
    ]

    # Minimum slope (threads/h) to emit a THREAD-LEAK-01 WARNING.
    slope_warning_h: float = 0.5

    _column = "threads_max"

    def judge(
        self, store: "Storage", window: Window, obs: Observation
    ) -> Optional[Finding]:
        fit = observed_fit(obs)
        slope_h = obs.value
        if fit.r2 < self.min_r2 or slope_h < self.slope_warning_h:
            return None

        process_name = obs.subject
        confidence = confidence_from_fit(
            fit, min_observation_hours=self.min_observation_hours
        )

        current_threads = obs.evidence["last_value"]
        thread_max = _host_threads_max(store)
        days_to_thread_max = (
            days_until(current_threads, thread_max, slope_h) if thread_max else None
        )

        evidence = {
            **proc_details(obs),
            "slope_threads_per_h": slope_h,
            "r2": fit.r2,
            "n": fit.n,
            "span_hours": fit.span_hours,
            "current_threads": current_threads,
            "days_to_thread_max": days_to_thread_max,
            "thread_max_estimate": thread_max,
            "thread_max_source": "this_host" if thread_max else "unknown",
        }

        summary = (
            f"{proc_label(process_name, obs.evidence['script'], obs.evidence['pid'])}:"
            f" スレッド数 +{slope_h:.1f}/h で単調増加"
            f" (R²={fit.r2:.2f}, {fit.span_hours:.1f}h観測)"
        )

        return Finding(
            rule_id=self.rule_id,
            severity=Severity.WARNING,
            subject=process_name,
            summary=summary,
            evidence=evidence,
            detected_at=(window.start_ts, window.end_ts),
            confidence=confidence,
        )


# ---------------------------------------------------------------------------
# ZOMBIE-01
# ---------------------------------------------------------------------------


@register
class ZombieRule(MeasuredRule):
    """Detect accumulating zombie processes from the per-scan zombie count.

    The process sampler records the number of processes in the zombie state on
    every scan (``proc_counts``); a linear trend is fitted to that series and
    INFO fires when the line rises by ``slope_warning_h`` per hour with
    ``R² >= min_r2`` and zombies are still present at the end of the window
    (confidence MEDIUM — the counts are exact, the trend is a regression).  A
    blip of one or two zombies in one scan is not a trend.  For DBs recorded
    before schema v4 the count is approximated as rows with ``cpu_pct=0``,
    ``rss=0`` and at most one thread (kernel threads by name left out), and the
    finding is marked
    ``confidence=LOW`` / ``method="approx"``.
    """

    rule_id = "ZOMBIE-01"
    category = "leak"
    title = "ゾンビプロセス増加疑い"
    default_severity = Severity.INFO
    min_observation_hours = 6.0
    requires_rows = ("proc_samples",)
    headline = Headline("ゾンビ増加率", "/h", threshold="slope_warning_h", digits=2)
    what = (
        "プロセス走査ごとのゾンビ数 (proc_counts) を時系列化し、"
        "増加傾向を線形回帰で検出する。傾きと R² が足りない一瞬のゾンビや、"
        "すでに回収されたゾンビは増加とみなさない"
    )
    why = (
        "ゾンビプロセスは親が wait() を呼ばないことで蓄積し、PID の枠を占有する。"
        "旧形式の DB では cpu_pct=0・rss=0・スレッド数 1 以下の組み合わせで近似する"
    )
    manual_commands = [
        "ps aux | grep ' Z '",
        "ps -o ppid= -p <ZOMBIE_PID>",
    ]

    # Minimum slope (zombies/h) and R² to emit INFO: a real accumulation is a
    # clear upward line, not a blip.
    slope_warning_h: float = 0.5
    min_r2: float = 0.7

    def recording_shortfall_hours(self, store: "Storage", window: Window) -> float:
        return fit_shortfall_hours(
            store, window, ("proc_counts", "ts"), ("proc_samples", "ts")
        )

    def observe(self, store: "Storage", window: Window) -> list[Observation]:
        series = self._counted_series(store, window)
        exact = bool(series)
        if not exact:
            series = self._approx_series(store, window)
        fit = fit_linear(
            series,
            min_points=12,
            min_span_hours=self.min_observation_hours,
            holes=window.holes,
        )
        if fit is None:
            return []
        return [
            Observation(
                subject="zombie_processes",
                identity=None,
                value=fit.slope_per_hour,
                evidence={
                    "method": "status" if exact else "approx",
                    "r2": fit.r2,
                    "n": fit.n,
                    "span_hours": fit.span_hours,
                    "last_value": series[-1][1],
                },
            )
        ]

    def judge(
        self, store: "Storage", window: Window, obs: Observation
    ) -> Optional[Finding]:
        fit = observed_fit(obs)
        slope_h = obs.value
        if fit.r2 < self.min_r2 or slope_h < self.slope_warning_h:
            return None

        exact = obs.evidence["method"] == "status"
        current = obs.evidence["last_value"]
        if exact and current < 1:
            return None
        if exact:
            summary = (
                f"ゾンビプロセス数が +{slope_h:.2f}/h の傾向で増加中"
                f" (現在 {current:.0f} 個, R²={fit.r2:.2f}, {fit.span_hours:.1f}h観測)"
            )
        else:
            summary = (
                f"ゾンビ近似プロセス数が +{slope_h:.2f}/h の傾向で増加中"
                f" (R²={fit.r2:.2f}, {fit.span_hours:.1f}h観測、近似値)"
            )
        confidence = Confidence.MEDIUM if exact else Confidence.LOW

        evidence = {
            "slope_per_h": slope_h,
            "r2": fit.r2,
            "n": fit.n,
            "span_hours": fit.span_hours,
            "method": obs.evidence["method"],
            "current_zombies": current if exact else None,
            "confidence": confidence.value,
        }

        return Finding(
            rule_id=self.rule_id,
            severity=Severity.INFO,
            subject="zombie_processes",
            summary=summary,
            evidence=evidence,
            detected_at=(window.start_ts, window.end_ts),
            confidence=confidence,
        )

    @staticmethod
    def _counted_series(store: "Storage", window: Window) -> list[tuple[float, float]]:
        """Exact per-scan zombie counts (schema v4); [] when not recorded."""
        if not store.has_table("proc_counts"):
            return []
        rows = store.rows("proc_counts", since=window.start_ts, until=window.end_ts)
        return [(float(r["ts"]), float(r["zombies"])) for r in rows]

    @staticmethod
    def _approx_series(store: "Storage", window: Window) -> list[tuple[float, float]]:
        """Pre-v4 fallback: count rows that look like zombies per scan."""
        # Query proc_samples for zombie approximation: psutil reads a zombie as
        # cpu_pct=0, rss=0 and one thread, so rows with cpu_pct=0 (or NULL),
        # rss=0 (or NULL) and num_threads<=1 (or NULL).  Kernel threads read the
        # same, and a pool of them grows and shrinks with load, so those named
        # like one (``kworker/0:1``, ``ksoftirqd/3``: a ``/`` in the name) are
        # left out.  Aggregated per distinct timestamp.
        try:
            rows = store.conn.execute(
                """
                SELECT s.ts,
                       COUNT(*) AS zombie_approx
                FROM proc_samples s
                LEFT JOIN proc_registry r ON r.proc_id = s.proc_id
                WHERE s.ts >= ? AND s.ts <= ?
                  AND (s.cpu_pct = 0 OR s.cpu_pct IS NULL)
                  AND (s.rss = 0 OR s.rss IS NULL)
                  AND (s.num_threads <= 1 OR s.num_threads IS NULL)
                  AND (r.name IS NULL OR instr(r.name, '/') = 0)
                GROUP BY s.ts
                ORDER BY s.ts
                """,
                (window.start_ts, window.end_ts),
            ).fetchall()
        except Exception:
            # Defensive: if query fails, skip gracefully.
            return []
        return [(float(r["ts"]), float(r["zombie_approx"])) for r in rows]
