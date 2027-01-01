"""Minutes of sustained pressure, read off the time the samples cover.

The system sampler writes a row every second (``sampling.system_interval``), so
"N minutes of pressure" can be neither the number of rows nor the distance
between the first and last row.  A minute counts when the pressure held for at
least half of it, measured as rows times the sample interval around that minute
(a recording can change its interval inside the window).  Seconds of pressure
inside a minute with nothing recorded do not count, and a minute that was not
recorded at all ends the run (``find_sustained_episodes`` breaks a run at any
missing minute), so a recorder stop is never added up as pressure.
"""

from __future__ import annotations

from typing import Sequence

from .trend import find_sustained_episodes

MINUTE = 60.0
HELD_SHARE = 0.5


# The sample interval of a minute is read off the steps this many minutes around it.
_NEARBY_MINUTES = 2


def _median_step(steps: Sequence[float]) -> float:
    ordered = sorted(steps)
    return ordered[len(ordered) // 2]


def sustained_minutes(
    stamped: Sequence[tuple[float, bool]], *, min_minutes: int
) -> list[tuple[float, float]]:
    """``(first minute start, last minute start)`` of each qualifying run.

    *stamped* is ascending ``(ts, is_hot)``.  A run is consecutive minutes in
    which the hot samples covered half the minute, at least *min_minutes* long.
    """
    hot_rows: dict[int, int] = {}
    steps: dict[int, list[float]] = {}
    nearby_sec = _NEARBY_MINUTES * MINUTE
    previous = None
    for ts, hot in stamped:
        minute = int(ts // MINUTE)
        hot_rows[minute] = hot_rows.get(minute, 0) + hot
        # A longer step is a hole in the recording, not its interval.
        if previous is not None and 0 < ts - previous <= nearby_sec:
            steps.setdefault(minute, []).append(ts - previous)
        previous = ts

    def held(minute: int, rows: int) -> bool:
        if not rows:
            return False
        nearby = [
            step
            for m in range(minute - _NEARBY_MINUTES, minute + _NEARBY_MINUTES + 1)
            for step in steps.get(m, ())
        ]
        return bool(nearby) and rows * _median_step(nearby) >= MINUTE * HELD_SHARE

    minutes = [
        (minute * int(MINUTE), minute * MINUTE, held(minute, rows))
        for minute, rows in sorted(hot_rows.items())
    ]
    return find_sustained_episodes(minutes, min_consecutive=min_minutes)


def minutes_range(shortest_longest: Sequence[int]) -> str:
    """``16〜20分``, or ``16分`` when both are the same."""
    return "〜".join(map(str, dict.fromkeys(shortest_longest))) + "分"
