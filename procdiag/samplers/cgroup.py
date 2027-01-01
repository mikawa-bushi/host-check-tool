"""Tier-2a cgroup sampler: per-service resource accounting via cgroup v2.

cgroup v2 (unified hierarchy) aggregates CPU time, memory, I/O bytes, and PID
counts at the systemd-unit boundary.  Because child processes are accounted to
their enclosing service cgroup, short-lived processes that escape the Tier-2b
process scan are still captured here.

Design choices:

* ``setup`` detects cgroup v2 by checking for ``cgroup.controllers`` under
  ``ctx.cgroup_root``.  If the file is absent (v1 or no cgroup), the sampler
  records a Japanese demotion note and returns an empty list from every
  ``collect`` call.
* The units (``.service`` / ``.scope`` under ``system.slice`` and the slices
  nested in it, and ``user.slice`` as a whole) are listed anew at every tick, so
  a container that one tick sees alive is recorded and one that ended is not.
* CPU and I/O columns are recorded as *deltas* relative to the previous
  observation.  The first collect after start skips those columns (``None``)
  because there is no baseline to diff against.  A unit that starts later, or
  starts again (its directory has another inode), counts from 0.
* ``io.stat`` lists the disk and every LVM / dm-crypt / md device on it, each
  with the same I/O.  Each device is differenced on its own and the deltas are
  summed, leaving out a stacked device only when the device below it is in the
  same ``io.stat``.
* Any single file read failure (permission error, missing file) degrades only
  that column to ``None`` — the rest of the row is still emitted.  This is the
  "partial demotion" strategy described in design §2.1.

Registry IDs are resolved via ``resolve_cg(unit_path, ts)`` — a callable
injected at construction time.  In production, the recorder binds
``Storage.cg_id_for``; in tests a simple counter stub suffices.
"""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path
from typing import Callable, Optional

from ..core.result import Capability
from ..core.sampler import RunContext, SampleBatch, Sampler, register_sampler
from ..core.util import CounterDelta
from ..storage import make_row
from .blockdev import counted_devices

# The cumulative counters kept per unit between ticks.
_COUNTERS = ("cpu", "io_r", "io_w")


def _list_units(root: Path) -> dict[str, int]:
    """The paths below *root* of the units to record, each with its inode.

    Slices are searched, because systemd puts the instances of a template into
    one of their own (``system-postgresql.slice/postgresql@16-main.service``).
    What lies below a unit is not: its usage is already in the unit's.
    Raises OSError when a slice that is there cannot be listed.
    """
    units: dict[str, int] = {}
    slices = ["system.slice"]
    while slices:
        parent = slices.pop()
        try:
            with os.scandir(root / parent) as entries:
                found = sorted((entry.name, entry.inode()) for entry in entries)
        except FileNotFoundError:
            continue
        for name, inode in found:
            if name.endswith(".slice"):
                slices.append(f"{parent}/{name}")
            elif name.endswith((".service", ".scope")):
                units[f"{parent}/{name}"] = inode
    # user.slice itself, not what is in it.
    if (root / "user.slice").is_dir():
        units["user.slice"] = 0  # never started again
    return units


def _read_int(path: Path) -> Optional[int]:
    """Return the integer content of *path*, or ``None`` on any error."""
    try:
        return int(path.read_text().strip())
    except Exception:
        return None


def _parse_cpu_stat(path: Path) -> Optional[int]:
    """Return ``usage_usec`` from a ``cpu.stat`` file, or ``None`` on failure."""
    try:
        text = path.read_text()
        for line in text.splitlines():
            if line.startswith("usage_usec "):
                return int(line.split()[1])
        return None
    except Exception:
        return None


def _parse_io_stat(path: Path) -> Optional[dict[str, tuple[int, int]]]:
    """Return ``{major:minor: (rbytes, wbytes)}`` of every device in an ``io.stat``.

    Each line of ``io.stat`` has the form::

        8:0 rbytes=N wbytes=N rios=N wios=N dbytes=N dios=N

    Returns ``None`` if the file is absent or unreadable.
    """
    try:
        text = path.read_text()
        devices: dict[str, tuple[int, int]] = {}
        for line in text.splitlines():
            parts = line.split()
            if len(parts) < 2:
                continue
            # parts[0] is the device major:minor; the rest are key=value pairs.
            rbytes = wbytes = 0
            for kv in parts[1:]:
                if kv.startswith("rbytes="):
                    rbytes += int(kv[7:])
                elif kv.startswith("wbytes="):
                    wbytes += int(kv[7:])
            devices[parts[0]] = (rbytes, wbytes)
        return devices
    except Exception:
        return None


@register_sampler
class CgroupSampler(Sampler):
    """Tier-2a: per-service resource accounting via the cgroup v2 unified tree.

    Reads ``cpu.stat``, ``memory.current``, ``memory.swap.current``,
    ``io.stat``, and ``pids.current`` for each unit under ``system.slice``
    and ``user.slice``.  Emits rows into ``cg_samples``.
    """

    name = "cgroup"
    title = "cgroup v2 サービス統計"
    tier = "T2a"
    interval_key = "cgroup_interval"
    what = "systemd ユニットごとの CPU/メモリ/I/O を cgroup v2 経由で記録する"
    why = (
        "短命な子プロセスの資源消費を cgroupに積算できるため、"
        "プロセス走査の隙間を埋める会計が可能になる"
    )
    manual_commands = [
        "systemd-cgtop",
        "cat /sys/fs/cgroup/system.slice/nginx.service/cpu.stat",
    ]

    def __init__(
        self,
        resolve_cg: Callable[[str, float], int],
    ) -> None:
        self._resolve_cg = resolve_cg
        # Cumulative cpu_usec / io bytes per (unit_path, counter) -> deltas.
        self._deltas = CounterDelta()
        # The units of the last tick; None before the first.
        self._units: Optional[dict[str, int]] = None
        self._enabled: bool = False  # set by setup()

    def setup(self, ctx: RunContext) -> None:
        """Detect cgroup v2 and record a demotion note if absent."""
        controllers = ctx.cgroup_root / "cgroup.controllers"
        if controllers.exists():
            ctx.capabilities[Capability.CGROUP_V2.value] = True
            self._enabled = True
        else:
            self._enabled = False
            ctx.lacks(
                Capability.CGROUP_V2,
                "cgroup: cgroup v2 統一ツリーが見つかりません"
                " (cgroup.controllers 不在)。"
                "cgroup 層のサンプリングをスキップします。"
                " v1 環境ではプロセス視点のみで診断します。",
            )

    def collect(self, ctx: RunContext) -> list[SampleBatch]:
        """Read one tick of cgroup metrics and return ``cg_samples`` rows."""
        if not self._enabled:
            return []

        units = self._refresh_units(ctx.cgroup_root)

        ts = time.time()
        rows: list[tuple] = []

        for unit_path in units:
            # A unit the registry cannot take (a DB that cannot be written)
            # costs its own row, not the whole tick, and keeps its baselines.
            try:
                cg_id = self._resolve_cg(unit_path, ts)
            except sqlite3.Error:
                continue
            unit_dir = ctx.cgroup_root / unit_path
            io_rbytes_delta, io_wbytes_delta = self._io_deltas(
                unit_path, _parse_io_stat(unit_dir / "io.stat"), ctx.sys_root
            )

            # Rows are emitted even when the delta columns are still None (the
            # first tick) so that memory/pids are captured from the start.
            rows.append(
                make_row(
                    "cg_samples",
                    ts=ts,
                    cg_id=cg_id,
                    cpu_usec_delta=self._delta(
                        unit_path, "cpu", _parse_cpu_stat(unit_dir / "cpu.stat")
                    ),
                    mem_current=_read_int(unit_dir / "memory.current"),
                    mem_swap=_read_int(unit_dir / "memory.swap.current"),
                    io_rbytes_delta=io_rbytes_delta,
                    io_wbytes_delta=io_wbytes_delta,
                    pids=_read_int(unit_dir / "pids.current"),
                )
            )

        return [SampleBatch(table="cg_samples", rows=rows)]

    def _refresh_units(self, root: Path) -> list[str]:
        """List the units and give those started since the last tick a baseline of 0.

        The units of the last tick again when they cannot be listed: taking them
        for ended ones would record all they ever used when they are back.
        """
        try:
            units = _list_units(root)
        except OSError:
            return list(self._units or ())
        if self._units is not None:
            for unit_path, _ in units.items() - self._units.items():
                self._deltas.update((unit_path, "cpu"), 0)
                self._deltas.update_each((unit_path, "io_r"), {})
                self._deltas.update_each((unit_path, "io_w"), {})
            for unit_path in self._units.keys() - units.keys():
                for counter in _COUNTERS:
                    self._deltas.forget((unit_path, counter))
        self._units = units
        return list(units)

    def _io_deltas(
        self,
        unit_path: str,
        devices: Optional[dict[str, tuple[int, int]]],
        sys_root: Path,
    ) -> tuple[Optional[int], Optional[int]]:
        """Bytes read and written since the last tick, over the devices that count.

        Each device is differenced on its own and only then added up, so a
        device that starts or stops counting (a loop device detached) is not
        I/O.  ``(None, None)`` when ``io.stat`` is unreadable or on the
        first tick; an unreadable tick leaves the baseline in place.
        """
        if devices is None:
            return None, None
        read = self._deltas.update_each(
            (unit_path, "io_r"), {dev: r for dev, (r, _) in devices.items()}
        )
        write = self._deltas.update_each(
            (unit_path, "io_w"), {dev: w for dev, (_, w) in devices.items()}
        )
        if read is None or write is None:
            return None, None
        counted = counted_devices(devices, sys_root)
        return sum(read[d] for d in counted), sum(write[d] for d in counted)

    def _delta(self, unit_path: str, counter: str, raw: Optional[int]) -> Optional[int]:
        """Per-tick delta of one cumulative counter; None when unreadable/first.

        An unreadable tick leaves the previous baseline in place, so the next
        readable tick still diffs against the last good value.
        """
        if raw is None:
            return None
        return self._deltas.update((unit_path, counter), raw)
