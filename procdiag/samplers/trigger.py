"""Spike-trigger: PSI threshold watcher with debounce and storm aggregation.

Maps to netdiag's ``alerting.StateMachine`` but is tailored for the
*procdiag* multi-type scenario (cpu / memory / io) rather than a single
healthy/degraded channel.

Design decisions that mirror alerting.py:

* ``observe`` receives the *current* system snapshot and the caller's
  monotonic clock value rather than using ``time.monotonic()`` directly,
  so the caller (and tests) retain full control of the clock.

* Per-type debounce: a given ``trigger_type`` cannot re-fire until
  ``spike_cooldown_sec`` seconds have elapsed since its last firing
  (monotonic clock).  Different types are tracked independently.

* Storm aggregation: once the total fire count within the trailing 5-minute
  window reaches ``spike_storm_threshold``, a single ``trigger_type="storm"``
  decision is emitted and the types that fired in the window stay silent until
  the window count falls below ``storm_threshold / 2`` (hysteresis).  A type
  that has not fired in the window still fires once, under its own name: a long
  CPU load must not hide the moment memory runs short.

* One decision per tick.  When several types are over their limits, the first
  one that may fire does, and the next one at the next tick.

* PSI averages lag: after a load ends, ``avg10`` stays above the limit for ten
  seconds and more, and a spike recorded then names processes that had nothing
  to do with it.  So the share of time stalled between two recent ticks
  (``SystemSnapshot.psi_recent``) must be above the limit as well.  It reaches
  back as far as the averages can be late, so that a short stall, over before
  the average shows it, is not missed.

PSI fallback (``psi_available=False``): instead of reading PSI fields the
trigger uses coarse system metrics from ``SystemSnapshot``:

  * cpu_total > 85  →  "cpu"
  * mem_available / mem_total < 0.10  →  "memory"
  * swap_out_delta > 0  →  "io"  (I/O proxy; same bucket as io PSI)
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Deque, Iterator

from ..config import TriggerConfig
from ..core.sampler import SystemSnapshot

# Length of the storm-detection sliding window in seconds.
_STORM_WINDOW_SEC = 300.0  # 5 minutes

# (trigger type, PSI key) in the order they are tried; the limit of a key is the
# ``TriggerConfig`` field ``psi_<key>``.
_PSI_LIMITS = (
    ("cpu", "cpu_some10"),
    ("memory", "mem_some10"),
    ("memory", "mem_full10"),
    ("io", "io_some10"),
)


@dataclass
class SpikeDecision:
    """Describes a single trigger event emitted by :class:`SpikeTrigger`.

    ``trigger_type`` is one of ``"cpu"``, ``"memory"``, ``"io"``, or
    ``"storm"`` (the last is produced only during storm mode).
    ``reason`` is a short Japanese string suitable for logging and the
    spike_events table.  ``psi_snapshot`` carries the raw PSI dict from the
    triggering ``SystemSnapshot``; it is ``None`` when PSI is unavailable.
    """

    trigger_type: str  # "cpu" | "memory" | "io" | "storm"
    reason: str  # 日本語の発火理由
    psi_snapshot: dict | None  # SystemSnapshot.psi at fire time


class SpikeTrigger:
    """Monitor a stream of ``SystemSnapshot`` observations for resource spikes.

    Instantiate once and call :meth:`observe` on every Tier-1 tick.

    Parameters
    ----------
    cfg:
        ``TriggerConfig`` from the main ``ProcdiagConfig``.
    psi_available:
        Set to ``True`` when ``/proc/pressure/*`` is readable.  The trigger
        then uses PSI ``some/full avg10`` values.  When ``False`` it falls
        back to the coarse CPU %, memory-available ratio, and swap-out delta
        from the snapshot.
    """

    def __init__(self, cfg: TriggerConfig, *, psi_available: bool) -> None:
        self._cfg = cfg
        self._psi_available = psi_available

        # Per-type: monotonic timestamp of the last successful fire.
        # Missing key ↔ never fired.
        self._last_fire: dict[str, float] = {}

        # Sliding window of (mono_now, trigger_type) pairs for storm detection.
        self._fires: Deque[tuple[float, str]] = deque()

        # True from the storm decision until the window has thinned out.
        self._in_storm: bool = False

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------

    def observe(self, snap: SystemSnapshot, mono_now: float) -> SpikeDecision | None:
        """Evaluate *snap* and return a :class:`SpikeDecision` or ``None``.

        ``mono_now`` must be ``time.monotonic()`` (or a synthetic value in
        tests).  It is used both for debounce checks and for maintaining the
        storm-detection window.
        """
        self._evict_old(mono_now)
        threshold = self._cfg.spike_storm_threshold
        if self._in_storm and len(self._fires) < threshold / 2.0:
            self._in_storm = False

        decision = next(
            (d for d in self._evaluate(snap) if self._may_fire(d, mono_now)), None
        )
        if decision is None:
            return None

        first_of_its_kind = not self._fired_lately(decision.trigger_type)
        self._last_fire[decision.trigger_type] = mono_now
        self._fires.append((mono_now, decision.trigger_type))

        if first_of_its_kind or self._in_storm:
            return decision
        if len(self._fires) >= threshold:
            self._in_storm = True
            return SpikeDecision(
                trigger_type="storm",
                reason=(
                    f"スパイクストーム: 直近5分で{len(self._fires)}回発火"
                    f" (閾値: {threshold}回)"
                ),
                psi_snapshot=snap.psi,
            )
        return decision

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _evict_old(self, mono_now: float) -> None:
        """Remove fire records older than the 5-minute storm window."""
        cutoff = mono_now - _STORM_WINDOW_SEC
        while self._fires and self._fires[0][0] <= cutoff:
            self._fires.popleft()

    def _fired_lately(self, kind: str) -> bool:
        """Whether *kind* fired within the storm window."""
        return any(fired == kind for _, fired in self._fires)

    def _may_fire(self, decision: SpikeDecision, mono_now: float) -> bool:
        """Whether neither the cooldown of its type nor a storm holds it back."""
        kind = decision.trigger_type
        if self._in_storm and self._fired_lately(kind):
            return False
        last = self._last_fire.get(kind)
        return last is None or mono_now - last >= self._cfg.spike_cooldown_sec

    def _evaluate(self, snap: SystemSnapshot) -> Iterator[SpikeDecision]:
        """A decision for every limit *snap* is over, in the order they are tried."""
        if self._psi_available:
            return self._evaluate_psi(snap)
        return self._evaluate_fallback(snap)

    def _evaluate_psi(self, snap: SystemSnapshot) -> Iterator[SpikeDecision]:
        """PSI-based evaluation (kernel ≥ 4.20 with CONFIG_PSI=y)."""
        average, recent = snap.psi or {}, snap.psi_recent or {}
        for trigger_type, key in _PSI_LIMITS:
            limit = getattr(self._cfg, f"psi_{key}")
            value = average.get(key) or 0.0
            # Without a share of stalled time the average alone decides.
            if value > limit and recent.get(key, value) > limit:
                yield SpikeDecision(
                    trigger_type=trigger_type,
                    reason=f"PSI {key.replace('_', ' ')}={value:.1f} > {limit}",
                    psi_snapshot=snap.psi,
                )

    def _evaluate_fallback(self, snap: SystemSnapshot) -> Iterator[SpikeDecision]:
        """Coarse fallback when PSI is unavailable (older kernels)."""
        if snap.cpu_total > 85.0:
            yield SpikeDecision(
                trigger_type="cpu",
                reason=f"CPU使用率={snap.cpu_total:.1f}% > 85% (PSI非対応フォールバック)",
                psi_snapshot=None,
            )

        if snap.mem_total > 0:
            avail_ratio = snap.mem_available / snap.mem_total
            if avail_ratio < 0.10:
                pct = avail_ratio * 100.0
                yield SpikeDecision(
                    trigger_type="memory",
                    reason=(
                        f"メモリavailable={pct:.1f}% < 10% (PSI非対応フォールバック)"
                    ),
                    psi_snapshot=None,
                )

        if snap.swap_out_delta > 0:
            yield SpikeDecision(
                trigger_type="io",
                reason=(
                    f"スワップアウト増分={snap.swap_out_delta}bytes > 0"
                    " (PSI非対応フォールバック)"
                ),
                psi_snapshot=None,
            )
