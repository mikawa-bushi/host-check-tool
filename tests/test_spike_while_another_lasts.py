"""A spike of one resource while another one is under pressure for longer, and
no spike for a pressure that is already over (PSI averages lag behind)."""

from __future__ import annotations

from pathlib import Path

import pytest

import procdiag.samplers.system as system_module
from procdiag.config import ProcdiagConfig, TriggerConfig
from procdiag.core.sampler import RunContext, SystemSnapshot
from procdiag.samplers.system import SystemSampler
from procdiag.samplers.trigger import SpikeTrigger


def _snap(**changes) -> SystemSnapshot:
    fields = dict(
        ts=0.0,
        cpu_total=10.0,
        cpu_max_core=10.0,
        mem_total=100,
        mem_available=50,
        swap_out_delta=0,
        psi=None,
    )
    return SystemSnapshot(**{**fields, **changes})


def _fired(trigger: SpikeTrigger, snaps: list[SystemSnapshot]) -> list[str]:
    decisions = (trigger.observe(s, float(i)) for i, s in enumerate(snaps))
    return [d.trigger_type for d in decisions if d is not None]


@pytest.mark.parametrize(
    "later",
    [{"mem_some10": 40.0}, {"mem_full10": 5.0}, {"io_some10": 80.0}],
    ids=["memory", "memory_full", "io"],
)
def test_a_spike_is_kept_while_the_cpu_is_already_under_pressure(later):
    busy = _snap(psi={"cpu_some10": 60.0})
    both = _snap(psi={"cpu_some10": 60.0, **later})
    trigger = SpikeTrigger(TriggerConfig(), psi_available=True)

    fired = _fired(trigger, [busy] * 5 + [both] * 5)

    assert fired == ["cpu", "io" if "io_some10" in later else "memory"]


def test_without_psi_low_memory_is_kept_while_the_cpu_is_busy():
    busy = _snap(cpu_total=99.0)
    both = _snap(cpu_total=99.0, mem_available=3, swap_out_delta=4096)
    trigger = SpikeTrigger(TriggerConfig(), psi_available=False)

    assert _fired(trigger, [busy] * 5 + [both] * 5) == ["cpu", "memory", "io"]


def test_a_storm_of_one_resource_does_not_hide_the_first_spike_of_another():
    config = TriggerConfig(spike_cooldown_sec=1, spike_storm_threshold=5)
    busy = _snap(psi={"cpu_some10": 60.0})
    both = _snap(psi={"cpu_some10": 60.0, "io_some10": 80.0})
    trigger = SpikeTrigger(config, psi_available=True)

    fired = _fired(trigger, [busy] * 20 + [both] * 20)

    assert fired == ["cpu"] * 4 + ["storm", "io"]


def test_the_spike_that_completes_a_storm_is_kept_when_it_is_the_first_of_its_kind():
    config = TriggerConfig(spike_cooldown_sec=1, spike_storm_threshold=5)
    busy = _snap(psi={"cpu_some10": 60.0})
    memory = _snap(psi={"mem_some10": 40.0})
    trigger = SpikeTrigger(config, psi_available=True)

    fired = _fired(trigger, [busy] * 4 + [memory] + [busy] * 5)

    assert fired == ["cpu"] * 4 + ["memory", "storm"]


class _Pressure:
    """A /proc whose cpu pressure the test sets, one tick per second."""

    def __init__(self, root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.file = root / "pressure" / "cpu"
        self.file.parent.mkdir()
        for name in ("memory", "io"):
            self._write(self.file.with_name(name), 0.0, 0)
        (root / "loadavg").write_text("1.0 1.0 1.0 1/1 1\n")
        self.total = 0
        self.now = 100.0
        monkeypatch.setattr(system_module.time, "monotonic", lambda: self.now)
        self.tick(avg10=0.0, stalled=0.0)
        self.ctx = RunContext(ProcdiagConfig(), proc_root=root)
        self.sampler = SystemSampler()
        self.sampler.setup(self.ctx)

    @staticmethod
    def _write(path: Path, avg10: float, total: int) -> None:
        averages = f"avg10={avg10:.2f} avg60=0.00 avg300=0.00 total={total}"
        path.write_text(f"some {averages}\nfull {averages}\n")

    def tick(self, *, avg10: float, stalled: float, seconds: float = 1.0) -> None:
        self.now += seconds
        self.total += int(stalled * 1e6)
        self._write(self.file, avg10, self.total)

    def snapshot(self, **pressure: float) -> SystemSnapshot:
        self.tick(**pressure)
        self.sampler.collect(self.ctx)
        assert self.sampler.last_snapshot is not None
        return self.sampler.last_snapshot


def test_no_spike_for_a_pressure_that_is_over(tmp_path, monkeypatch):
    # Measured on a PC: a load of 12 s, ended at the 13th second.
    host = _Pressure(tmp_path, monkeypatch)
    after = [51.2, 51.2, 43.2, 43.2, 36.5, 36.5, 30.8, 30.8, 25.2, 25.2, 20.6]
    trigger = SpikeTrigger(TriggerConfig(), psi_available=True)

    host.snapshot(avg10=51.2, stalled=1.0)
    ended = [host.snapshot(avg10=a, stalled=0.02) for a in after]

    assert _fired(trigger, ended[3:]) == []


def test_a_short_stall_is_kept_though_the_average_follows_it_later(
    tmp_path, monkeypatch
):
    # The kernel updates avg10 every 2 s: the stall is over when it shows.
    host = _Pressure(tmp_path, monkeypatch)
    trigger = SpikeTrigger(TriggerConfig(), psi_available=True)

    ticks = [(0.0, 0.9), (0.0, 0.1), (0.0, 0.0), (35.0, 0.0), (35.0, 0.0)]
    stall = [host.snapshot(avg10=a, stalled=share) for a, share in ticks]

    assert _fired(trigger, stall) == ["cpu"]


def test_the_spike_of_a_load_that_goes_on_and_off_is_kept(tmp_path, monkeypatch):
    host = _Pressure(tmp_path, monkeypatch)
    trigger = SpikeTrigger(TriggerConfig(), psi_available=True)

    pauses_then_runs = [
        host.snapshot(avg10=35.0, stalled=share) for share in (0.0, 0.05, 0.9)
    ]

    assert _fired(trigger, pauses_then_runs[:2]) == []
    assert _fired(trigger, pauses_then_runs[2:]) == ["cpu"]


def test_a_slow_sampling_interval_does_not_thin_out_a_new_load(tmp_path, monkeypatch):
    host = _Pressure(tmp_path, monkeypatch)
    trigger = SpikeTrigger(TriggerConfig(), psi_available=True)

    half_a_minute_later = host.snapshot(avg10=32.0, stalled=5.0, seconds=30.0)

    assert _fired(trigger, [half_a_minute_later]) == ["cpu"]
