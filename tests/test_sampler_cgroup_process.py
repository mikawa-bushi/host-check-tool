"""Tests for CgroupSampler (T2a) and ProcessSampler (T2b).

Covers:
- CgroupSampler with a pseudo cgroup v2 tree:
  * Two collects produce correct CPU/IO deltas on the second run.
  * Missing files result in None columns (partial demotion).
  * Column count matches the cg_samples contract.
  * v1 tree (no cgroup.controllers) disables the sampler and yields [].
- ProcessSampler with live psutil:
  * Column count matches the proc_samples contract.
  * The current process is captured.
  * A PID's first collect gives its CPU since it started; the second one
    gives psutil's cpu_percent since the first.
  * AccessDenied on io_counters increments io_denied / io_total.
  * PSS is read from a fixture smaps_rollup when the proc_id is in pss_targets.
- Registry stub: same (name, hash) always resolves to the same proc_id.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import psutil
import pytest

from procdiag.config import ProcdiagConfig
from procdiag.core import Capability
from procdiag.core.sampler import RunContext
from procdiag.samplers.cgroup import CgroupSampler
from procdiag.samplers.process import ProcessSampler

# ---------------------------------------------------------------------------
# Helpers / stubs
# ---------------------------------------------------------------------------

CG_EXPECTED_COLS = 8  # ts, cg_id, cpu_usec_delta, mem_current, mem_swap,
#                        io_rbytes_delta, io_wbytes_delta, pids

PROC_EXPECTED_COLS = 11  # ts, proc_id, pid, cpu_pct, rss, pss,
#                           num_threads, num_fds, io_read_delta, io_write_delta,
#                           rss_file


class _CgStub:
    """Simple stub for resolve_cg: assigns sequential IDs keyed by unit_path."""

    def __init__(self) -> None:
        self._map: dict[str, int] = {}
        self._counter = 0

    def __call__(self, unit_path: str, ts: float) -> int:
        if unit_path not in self._map:
            self._counter += 1
            self._map[unit_path] = self._counter
        return self._map[unit_path]


class _ProcStub:
    """Stub for resolve_proc: returns stable IDs for (name, hash) pairs."""

    def __init__(self) -> None:
        self._map: dict[tuple[str, str], int] = {}
        self._counter = 0
        self.calls: list[tuple[str, str, str, float]] = []

    def __call__(self, name: str, hash12: str, sample: str, ts: float) -> int:
        self.calls.append((name, hash12, sample, ts))
        key = (name, hash12)
        if key not in self._map:
            self._counter += 1
            self._map[key] = self._counter
        return self._map[key]


def _make_ctx(
    config: ProcdiagConfig | None = None,
    cgroup_root: Path | None = None,
    proc_root: Path | None = None,
) -> RunContext:
    cfg = config or ProcdiagConfig()
    kwargs: dict = {}
    if cgroup_root is not None:
        kwargs["cgroup_root"] = cgroup_root
    if proc_root is not None:
        kwargs["proc_root"] = proc_root
    return RunContext(cfg, **kwargs)


def _mock_proc(
    pid: int,
    *,
    name: str = "worker",
    status: str = "sleeping",
    cpu_seconds: float = 0.0,
    age: float = 60.0,
) -> MagicMock:
    """A process that started *age* seconds ago and has used *cpu_seconds* since."""
    m = MagicMock(spec=psutil.Process)
    m.pid = pid
    m.name.return_value = name
    m.cmdline.return_value = [name]
    m.status.return_value = status
    m.cpu_percent.return_value = 0.0
    m.cpu_times.return_value = MagicMock(user=cpu_seconds, system=0.0)
    # psutil adds the boot time of /proc/stat (whole seconds) to the start
    # time since boot.
    m.create_time.return_value = (
        psutil.boot_time() + time.clock_gettime(time.CLOCK_BOOTTIME) - age
    )
    m.memory_info.return_value = MagicMock(rss=0)
    m.num_threads.return_value = 1
    m.num_fds.return_value = 3
    m.io_counters.return_value = MagicMock(read_bytes=0, write_bytes=0)
    m.rlimit.return_value = (1024, 524288)
    return m


FIXTURES = Path(__file__).parent / "fixtures"
CGROUP_TREE = FIXTURES / "cgroup_tree"
CGROUP_TREE_V1 = FIXTURES / "cgroup_tree_v1"
PROC_ROOT_FIXTURE = FIXTURES / "proc_root"


# ---------------------------------------------------------------------------
# CgroupSampler tests
# ---------------------------------------------------------------------------


class TestCgroupSamplerV2:
    """Tests against the pseudo cgroup_tree (v2 — has cgroup.controllers)."""

    def _sampler(self) -> tuple[CgroupSampler, _CgStub]:
        stub = _CgStub()
        return CgroupSampler(resolve_cg=stub), stub

    def test_setup_detects_v2(self):
        sampler, _ = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)
        assert ctx.capabilities.get("cgroup_v2") is True
        assert ctx.unobserved == {}

    def test_first_collect_returns_batches(self):
        sampler, _ = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)
        batches = sampler.collect(ctx)
        assert len(batches) == 1
        batch = batches[0]
        assert batch.table == "cg_samples"
        assert len(batch.rows) > 0

    def test_row_column_count(self):
        sampler, _ = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)
        batches = sampler.collect(ctx)
        for row in batches[0].rows:
            assert (
                len(row) == CG_EXPECTED_COLS
            ), f"Expected {CG_EXPECTED_COLS} columns, got {len(row)}: {row}"

    def test_first_collect_cpu_delta_is_none(self):
        """On the very first collect, cpu_usec_delta must be None (no baseline)."""
        sampler, _ = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)
        batches = sampler.collect(ctx)
        # column index 2 is cpu_usec_delta
        for row in batches[0].rows:
            assert (
                row[2] is None
            ), f"Expected None cpu_usec_delta on first collect, got {row[2]}"

    def test_second_collect_cpu_delta_correct(self):
        """After the first collect establishes a baseline, the delta is correct."""
        sampler, _ = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)

        # First collect establishes baseline.
        sampler.collect(ctx)

        # Bump the cpu.stat files so the second collect sees a delta.
        nginx_cpu = CGROUP_TREE / "system.slice" / "nginx.service" / "cpu.stat"
        original = nginx_cpu.read_text()
        try:
            nginx_cpu.write_text(
                "usage_usec 6000000\nuser_usec 3500000\nsystem_usec 2500000\n"
            )
            batches2 = sampler.collect(ctx)
        finally:
            nginx_cpu.write_text(original)

        rows2 = batches2[0].rows
        # Find the nginx row (unit_path = "system.slice/nginx.service")
        # cg_id is resolved by stub; we search by matching cg_id we know is 1
        # Actually check by position: stub assigns IDs in enum order.
        # Find row where cpu_usec_delta == 1_000_000
        nginx_rows = [r for r in rows2 if r[2] == 1_000_000]
        assert (
            len(nginx_rows) == 1
        ), f"Expected exactly 1 nginx row with delta=1_000_000; rows={rows2}"

    def test_second_collect_io_delta_correct(self):
        """IO deltas are correct on the second collect."""
        sampler, _ = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)
        sampler.collect(ctx)  # establish baseline

        # First collect has io_rbytes_delta=None; second should compute delta.
        # We bump the io.stat for nginx.
        nginx_io = CGROUP_TREE / "system.slice" / "nginx.service" / "io.stat"
        original = nginx_io.read_text()
        try:
            # Original: rbytes = 102400 + 10240 = 112640, wbytes = 51200 + 5120 = 56320
            # New:       rbytes += 1000, wbytes += 500
            nginx_io.write_text(
                "8:0 rbytes=103400 wbytes=51700 rios=11 wios=6 dbytes=0 dios=0\n"
                "8:16 rbytes=10240 wbytes=5120 rios=2 wios=1 dbytes=0 dios=0\n"
            )
            batches2 = sampler.collect(ctx)
        finally:
            nginx_io.write_text(original)

        rows2 = batches2[0].rows
        # io_rbytes_delta is column index 5, io_wbytes_delta is 6
        # nginx row delta should be rbytes_delta=1000, wbytes_delta=500
        nginx_rows = [r for r in rows2 if r[5] == 1000 and r[6] == 500]
        assert (
            len(nginx_rows) == 1
        ), f"Expected nginx row with io_rbytes_delta=1000, wbytes_delta=500; rows={rows2}"

    def test_missing_io_stat_yields_none(self):
        """cron.service has no io.stat — io columns must be None."""
        sampler, stub = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)
        sampler.collect(ctx)

        # Force second collect so delta logic runs.
        batches2 = sampler.collect(ctx)
        rows2 = batches2[0].rows

        # Find the cron.service row.  It has io columns None.
        # cron.service has pids=1, which is unique.
        cron_rows = [r for r in rows2 if r[7] == 1]
        assert len(cron_rows) >= 1, "Expected at least one cron.service row (pids=1)"
        cron_row = cron_rows[0]
        assert cron_row[5] is None, "io_rbytes_delta should be None for cron.service"
        assert cron_row[6] is None, "io_wbytes_delta should be None for cron.service"

    def test_services_enumerate_correctly(self):
        """Three .service units under system.slice should be enumerated."""
        sampler, stub = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)
        batches = sampler.collect(ctx)

        unit_ids_seen = {row[1] for row in batches[0].rows}
        # cron, mysql, nginx — 3 services + potentially user.slice
        assert len(unit_ids_seen) >= 3

    def test_cg_id_stable_across_collects(self):
        """The same unit_path returns the same cg_id on successive collects."""
        sampler, stub = self._sampler()
        ctx = _make_ctx(cgroup_root=CGROUP_TREE)
        sampler.setup(ctx)

        b1 = sampler.collect(ctx)
        b2 = sampler.collect(ctx)

        ids1 = {row[1] for row in b1[0].rows}
        ids2 = {row[1] for row in b2[0].rows}
        assert ids1 == ids2, "cg_ids must be stable across collects"

    def _tree(self, tmp_path):
        """A sampler on its own cgroup tree, and how to add a unit to it and
        which units it records at each tick."""
        tree = tmp_path / "cgroup_tree"
        shutil.copytree(CGROUP_TREE, tree)
        sampler, stub = self._sampler()
        ctx = _make_ctx(cgroup_root=tree)
        sampler.setup(ctx)

        def add(path: str, usage_usec: int = 0) -> Path:
            unit = tree / path
            unit.mkdir(parents=True, exist_ok=True)
            (unit / "cpu.stat").write_text(f"usage_usec {usage_usec}\n")
            return unit

        def tick() -> dict[str, tuple]:
            names = {}
            [batch] = sampler.collect(ctx)
            for row in batch.rows:
                [name] = [n for n, cg_id in stub._map.items() if cg_id == row[1]]
                names[name] = row
            return names

        return add, tick

    def test_all_a_container_used_since_it_started_is_recorded(self, tmp_path):
        """One that one tick saw alive is recorded too."""
        add, tick = self._tree(tmp_path)
        unit = "system.slice/docker-0123.scope"
        tick()

        directory = add(unit, usage_usec=1_000)
        (directory / "io.stat").write_text("8:0 rbytes=70 wbytes=90\n")
        first = tick()[unit]
        add(unit, usage_usec=5_000)

        assert (first[2], first[5], first[6]) == (1_000, 70, 90)
        assert tick()[unit][2] == 4_000

    def test_what_a_unit_used_before_the_recording_is_not_recorded(self, tmp_path):
        add, tick = self._tree(tmp_path)
        unit = "system.slice/nginx.service"
        add(unit, usage_usec=9_000)

        assert tick()[unit][2] is None

    def test_a_failed_listing_does_not_restart_the_counters(self, tmp_path):
        """EMFILE, for example.  The units of the last tick are still read."""
        add, tick = self._tree(tmp_path)
        unit = "system.slice/nginx.service"
        add(unit, usage_usec=9_000)
        tick()

        add(unit, usage_usec=9_500)
        with patch("os.scandir", side_effect=OSError(24, "Too many open files")):
            failed = tick()[unit][2]
        add(unit, usage_usec=9_700)

        assert (failed, tick()[unit][2]) == (500, 200)

    def test_an_ended_container_gets_no_more_rows(self, tmp_path):
        add, tick = self._tree(tmp_path)
        unit = "system.slice/docker-0123.scope"
        directory = add(unit)
        assert unit in tick()

        shutil.rmtree(directory)

        assert unit not in tick()

    def test_a_unit_started_again_counts_from_zero(self, tmp_path):
        add, tick = self._tree(tmp_path)
        unit = "system.slice/backup.service"
        directory = add(unit, usage_usec=8_000)
        tick()
        shutil.rmtree(directory)
        tick()

        add(unit, usage_usec=9_000)

        assert tick()[unit][2] == 9_000

    def test_a_unit_restarted_between_two_ticks_counts_from_zero(self, tmp_path):
        add, tick = self._tree(tmp_path)
        unit = "system.slice/backup.service"
        directory = add(unit, usage_usec=8_000)
        tick()
        restarted = add("new", usage_usec=9_000)
        shutil.rmtree(directory)
        restarted.rename(directory)

        assert tick()[unit][2] == 9_000

    def test_units_in_nested_slices_are_recorded(self, tmp_path):
        """systemd puts the instances of a template into a slice of their own."""
        add, tick = self._tree(tmp_path)
        add("system.slice/system-postgresql.slice/postgresql@16-main.service")
        add("system.slice/system-a.slice/system-a-b.slice/a-b@1.service")
        add("system.slice/containerd.service/kubelet.service")

        recorded = tick()

        assert (
            "system.slice/system-postgresql.slice/postgresql@16-main.service"
            in recorded
        )
        assert "system.slice/system-a.slice/system-a-b.slice/a-b@1.service" in recorded
        # Already counted in the unit that holds it.
        assert "system.slice/containerd.service/kubelet.service" not in recorded


class TestCgroupSamplerV1:
    """Tests against a cgroup tree without cgroup.controllers (v1/absent)."""

    def test_setup_detects_non_v2(self):
        stub = _CgStub()
        sampler = CgroupSampler(resolve_cg=stub)
        ctx = _make_ctx(cgroup_root=CGROUP_TREE_V1)
        sampler.setup(ctx)
        assert ctx.capabilities.get("cgroup_v2") is False
        assert "cgroup v2" in ctx.unobserved[Capability.CGROUP_V2]

    def test_collect_returns_empty_when_disabled(self):
        stub = _CgStub()
        sampler = CgroupSampler(resolve_cg=stub)
        ctx = _make_ctx(cgroup_root=CGROUP_TREE_V1)
        sampler.setup(ctx)
        assert sampler.collect(ctx) == []

    def test_run_returns_empty_when_disabled(self):
        """Defensive wall: run() must also return [] when disabled."""
        stub = _CgStub()
        sampler = CgroupSampler(resolve_cg=stub)
        ctx = _make_ctx(cgroup_root=CGROUP_TREE_V1)
        sampler.setup(ctx)
        assert sampler.run(ctx) == []


# ---------------------------------------------------------------------------
# ProcessSampler tests
# ---------------------------------------------------------------------------


class TestProcessSampler:
    """Tests for ProcessSampler against the live process table."""

    def _sampler(self) -> tuple[ProcessSampler, _ProcStub]:
        stub = _ProcStub()
        return ProcessSampler(resolve_proc=stub), stub

    def test_collect_returns_batch(self):
        sampler, _ = self._sampler()
        ctx = _make_ctx()
        sampler.setup(ctx)
        batches = sampler.collect(ctx)
        assert [b.table for b in batches] == ["proc_samples", "proc_counts"]
        assert len(batches[0].rows) > 0
        ((_ts, total, zombies, _oom_kills),) = batches[1].rows
        assert total == len(batches[0].rows) and 0 <= zombies <= total

    def test_zombies_counted_and_fd_limits_recorded(self):
        """Zombie state comes from oneshot's status(); limits once per identity."""
        recorded: list[tuple[int, int, int]] = []
        stub = _ProcStub()
        sampler = ProcessSampler(
            resolve_proc=stub, record_fd_limits=lambda *a: recorded.append(a)
        )
        ctx = _make_ctx()
        procs = {
            10: _mock_proc(10, status=psutil.STATUS_ZOMBIE),
            11: _mock_proc(11),
        }
        with (
            patch("psutil.pids", return_value=list(procs)),
            patch("psutil.Process", side_effect=lambda pid: procs[pid]),
        ):
            batches = sampler.collect(ctx)

        assert batches[1].rows[0][1:3] == (2, 1)  # total, zombies
        # Both PIDs share one identity ("worker"), so the limit is recorded once.
        assert len(recorded) == 1 and recorded[0][1:] == (1024, 524288)

    @pytest.mark.parametrize(
        "vmstat, expected",
        [
            ("pgfault 9\noom_kill 68\nzone_reclaim_success 0\n", 68),
            ("pgfault 9\n", None),  # before Linux 4.13
            (None, None),
        ],
    )
    def test_each_scan_records_the_kernels_count_of_oom_kills(
        self, tmp_path, vmstat, expected
    ):
        if vmstat is not None:
            (tmp_path / "vmstat").write_text(vmstat)
        sampler, _ = self._sampler()

        with patch("psutil.pids", return_value=[]):
            batches = sampler.collect(_make_ctx(proc_root=tmp_path))

        assert batches[1].rows[0][3] == expected

    def test_a_restart_with_another_fd_limit_is_recorded(self):
        recorded: list[tuple[int, int]] = []
        sampler = ProcessSampler(
            resolve_proc=_ProcStub(),
            record_fd_limits=lambda _proc_id, *limits: recorded.append(limits),
        )
        ctx = _make_ctx()
        for pid, limits in ((10, (1024, 4096)), (11, (65536, 65536))):
            proc = _mock_proc(pid)
            proc.rlimit.return_value = limits
            with (
                patch("psutil.pids", return_value=[pid]),
                patch("psutil.Process", return_value=proc),
            ):
                sampler.collect(ctx)
                sampler.collect(ctx)

        assert recorded == [(1024, 4096), (65536, 65536)]

    def test_a_process_whose_identity_cannot_be_registered_costs_only_its_row(self):
        def resolve(name: str, hash12: str, sample: str, ts: float) -> int:
            if name == "broken":
                raise RuntimeError("registry write failed")
            return 1

        sampler = ProcessSampler(resolve_proc=resolve)
        procs = {10: _mock_proc(10, name="broken"), 11: _mock_proc(11)}
        with (
            patch("psutil.pids", return_value=list(procs)),
            patch("psutil.Process", side_effect=lambda pid: procs[pid]),
        ):
            batches = sampler.collect(_make_ctx())

        assert [row[2] for row in batches[0].rows] == [11]
        assert batches[1].rows[0][1] == 1

    def test_row_column_count(self):
        sampler, _ = self._sampler()
        ctx = _make_ctx()
        sampler.setup(ctx)
        batches = sampler.collect(ctx)
        for row in batches[0].rows:
            assert (
                len(row) == PROC_EXPECTED_COLS
            ), f"Expected {PROC_EXPECTED_COLS} columns, got {len(row)}: {row}"

    def test_current_process_captured(self):
        """The current Python process must appear in the results."""
        sampler, _ = self._sampler()
        ctx = _make_ctx()
        sampler.setup(ctx)
        batches = sampler.collect(ctx)
        my_pid = os.getpid()
        pids_in_batch = {row[2] for row in batches[0].rows}
        assert (
            my_pid in pids_in_batch
        ), f"Current process PID {my_pid} not found in proc_samples rows"

    def test_first_collect_reports_cpu_since_the_process_started(self):
        """A PID's first sample has no earlier reading; its whole life is the window."""
        sampler, _ = self._sampler()
        job = _mock_proc(4242, name="batch-job", cpu_seconds=3.0, age=4.0)
        job.cpu_percent.return_value = 12.5
        with (
            patch("psutil.pids", return_value=[4242]),
            patch("psutil.Process", return_value=job),
        ):
            first = sampler.collect(_make_ctx())[0].rows
            second = sampler.collect(_make_ctx())[0].rows
        # Column index 3 is cpu_pct.
        assert first[0][3] == pytest.approx(75.0, abs=1.5)
        assert second[0][3] == 12.5

    def test_first_collect_leaves_cpu_empty_for_a_process_younger_than_a_second(self):
        """CPU time and start time are ticks of 10 ms: a few ticks over a few ms is noise."""
        sampler, _ = self._sampler()
        blink = _mock_proc(4243, name="blink", cpu_seconds=0.05, age=0.02)
        job = _mock_proc(4244, name="job", cpu_seconds=1.9, age=2.0)
        with (
            patch("psutil.pids", return_value=[4243, 4244]),
            patch(
                "psutil.Process", side_effect=lambda pid: {4243: blink, 4244: job}[pid]
            ),
        ):
            rows = {r[2]: r for r in sampler.collect(_make_ctx())[0].rows}
        assert rows[4243][3] is None
        assert rows[4244][3] == pytest.approx(95.0, abs=5.0)

    def test_first_collect_leaves_cpu_empty_when_the_start_time_is_in_the_future(self):
        sampler, _ = self._sampler()
        job = _mock_proc(4245, name="job", cpu_seconds=1.0, age=-3.0)
        with (
            patch("psutil.pids", return_value=[4245]),
            patch("psutil.Process", return_value=job),
        ):
            rows = sampler.collect(_make_ctx())[0].rows
        assert [r[2] for r in rows] == [4245]
        assert rows[0][3] is None

    @pytest.mark.parametrize(
        "error", [RuntimeError("line 'btime' not found in /proc/stat"), OSError("EIO")]
    )
    def test_collect_goes_on_when_the_boot_time_cannot_be_read(self, error):
        """Without the boot time a first cpu_pct cannot be measured; the rows still are."""
        sampler, _ = self._sampler()
        job = _mock_proc(4246, name="job", cpu_seconds=3.0, age=4.0)
        job.cpu_percent.return_value = 12.5
        ctx = _make_ctx()
        with (
            patch("psutil.pids", return_value=[4246]),
            patch("psutil.Process", return_value=job),
            patch("psutil.boot_time", side_effect=error),
        ):
            first = sampler.run(ctx)
            second = sampler.run(ctx)
        assert ctx.notes == []
        assert [r[2] for r in first[0].rows] == [4246]
        assert first[0].rows[0][3] is None
        assert second[0].rows[0][3] == 12.5

    def test_second_collect_cpu_pct_non_none(self):
        """On the second collect, cpu_pct for the current process is non-None."""
        sampler, _ = self._sampler()
        ctx = _make_ctx()
        sampler.setup(ctx)
        sampler.collect(ctx)  # first tick: establishes baseline

        # Short sleep to give psutil a non-zero interval.
        time.sleep(0.05)
        batches2 = sampler.collect(ctx)
        my_pid = os.getpid()
        my_rows = [r for r in batches2[0].rows if r[2] == my_pid]
        assert len(my_rows) == 1
        # cpu_pct should now be a float (possibly 0.0 but not None).
        assert (
            my_rows[0][3] is not None
        ), f"cpu_pct should not be None on second collect for PID {my_pid}"
        assert isinstance(my_rows[0][3], float)

    def test_rss_is_int(self):
        """RSS must be a non-negative integer for the current process."""
        sampler, _ = self._sampler()
        ctx = _make_ctx()
        sampler.setup(ctx)
        batches = sampler.collect(ctx)
        my_pid = os.getpid()
        my_rows = [r for r in batches[0].rows if r[2] == my_pid]
        assert len(my_rows) == 1
        rss = my_rows[0][4]
        assert isinstance(rss, int) and rss >= 0

    def test_io_denied_increments_counter(self):
        """When io_counters raises AccessDenied, io_denied must increment."""
        sampler, stub = self._sampler()
        ctx = _make_ctx()
        sampler.setup(ctx)

        # Monkeypatch: make every io_counters call raise AccessDenied.
        original_io = psutil.Process.io_counters

        def _raise_access_denied(self):
            raise psutil.AccessDenied(self.pid)

        psutil.Process.io_counters = _raise_access_denied
        try:
            sampler.io_denied = 0
            sampler.io_total = 0
            sampler.collect(ctx)
        finally:
            psutil.Process.io_counters = original_io

        assert sampler.io_total > 0, "io_total should be > 0 after collect"
        assert (
            sampler.io_denied > 0
        ), "io_denied should be > 0 when all io_counters denied"
        assert sampler.io_denied <= sampler.io_total

    def test_io_denied_columns_are_none(self):
        """io_read_delta and io_write_delta must be None when AccessDenied."""
        sampler, stub = self._sampler()
        ctx = _make_ctx()
        sampler.setup(ctx)

        original_io = psutil.Process.io_counters

        def _raise_access_denied(self):
            raise psutil.AccessDenied(self.pid)

        psutil.Process.io_counters = _raise_access_denied
        try:
            batches = sampler.collect(ctx)
        finally:
            psutil.Process.io_counters = original_io

        for row in batches[0].rows:
            # io_read_delta = index 8, io_write_delta = index 9
            assert row[8] is None, f"io_read_delta should be None; row={row}"
            assert row[9] is None, f"io_write_delta should be None; row={row}"

    def test_pss_not_read_when_not_in_targets(self):
        """PSS column must be None when proc_id is not in pss_targets."""
        sampler, _ = self._sampler()
        ctx = _make_ctx(proc_root=PROC_ROOT_FIXTURE)
        sampler.setup(ctx)
        batches = sampler.collect(ctx)
        for row in batches[0].rows:
            # pss is column index 5
            assert (
                row[5] is None
            ), f"pss should be None when proc_id not in pss_targets; row={row}"

    def test_pss_read_when_in_targets(self):
        """PSS must be read from smaps_rollup when proc_id is in pss_targets."""
        # Use the fixture proc_root which has PID 1234 with a smaps_rollup.
        sampler, stub = self._sampler()
        ctx = _make_ctx(proc_root=PROC_ROOT_FIXTURE)
        sampler.setup(ctx)

        # Build a fake Process object for PID 1234.
        mock_proc = MagicMock(spec=psutil.Process)
        mock_proc.pid = 1234
        mock_proc.name.return_value = "testproc"
        mock_proc.cmdline.return_value = ["testproc"]
        mock_proc.cpu_percent.return_value = 5.0
        mock_proc.cpu_times.return_value = MagicMock(user=1.0, system=0.0)
        mock_proc.create_time.return_value = psutil.boot_time()
        mock_proc.memory_info.return_value = MagicMock(rss=1024 * 1024)
        mock_proc.num_threads.return_value = 2
        mock_proc.num_fds.return_value = 5
        mock_io = MagicMock()
        mock_io.read_bytes = 1000
        mock_io.write_bytes = 500
        mock_proc.io_counters.return_value = mock_io
        mock_proc.status.return_value = "running"

        # Patch psutil.pids to return only PID 1234,
        # and psutil.Process constructor to return our mock.
        with (
            patch("psutil.pids", return_value=[1234]),
            patch(
                "psutil.Process",
                side_effect=lambda pid: (
                    mock_proc if pid == 1234 else psutil.NoSuchProcess(pid)
                ),
            ),
        ):
            # Force the cache to use our mock by pre-populating it.
            sampler._pid_cache = {}
            sampler._prev_io = {}

            # First tick for PID 1234: registers it and sets the cpu_percent baseline.
            b1 = sampler.collect(ctx)

        # Get the proc_id assigned to "testproc".
        rows1 = b1[0].rows
        testproc_rows = [r for r in rows1 if r[2] == 1234]
        assert (
            len(testproc_rows) == 1
        ), f"Expected testproc row with PID 1234; got rows={rows1}"
        proc_id_1234 = testproc_rows[0][1]

        # Add this proc_id to pss_targets.
        sampler.pss_targets.add(proc_id_1234)

        # Second tick — pss should now be read from smaps_rollup.
        with (
            patch("psutil.pids", return_value=[1234]),
            patch(
                "psutil.Process",
                side_effect=lambda pid: (
                    mock_proc if pid == 1234 else psutil.NoSuchProcess(pid)
                ),
            ),
        ):
            b2 = sampler.collect(ctx)

        rows2 = b2[0].rows
        testproc_rows2 = [r for r in rows2 if r[2] == 1234]
        assert len(testproc_rows2) == 1
        pss_val = testproc_rows2[0][5]
        # smaps_rollup has Pss: 6144 kB = 6291456 bytes
        assert (
            pss_val == 6144 * 1024
        ), f"Expected PSS = {6144 * 1024} bytes, got {pss_val}"

    def test_stable_proc_id_for_same_name_and_hash(self):
        """The stub must return the same proc_id for the same (name, hash) pair."""
        sampler, stub = self._sampler()
        ctx = _make_ctx()
        sampler.setup(ctx)
        sampler.collect(ctx)
        time.sleep(0.05)
        sampler.collect(ctx)

        # Build a mapping: (name, hash) -> set of proc_ids seen.
        seen: dict[tuple[str, str], set[int]] = {}
        for name, hash12, _sample, _ts in stub.calls:
            key = (name, hash12)
            proc_id = stub._map[key]
            seen.setdefault(key, set()).add(proc_id)

        # Each (name, hash) pair must map to exactly one proc_id.
        for key, ids in seen.items():
            assert (
                len(ids) == 1
            ), f"(name, hash) = {key} resolved to multiple proc_ids: {ids}"

    def test_run_wraps_collect_with_defensive_wall(self):
        """run() must not propagate exceptions from collect()."""
        stub = _ProcStub()
        sampler = ProcessSampler(resolve_proc=stub)
        ctx = _make_ctx()
        sampler.setup(ctx)

        # Force collect to raise.
        def _broken_collect(ctx):
            raise RuntimeError("テスト用の強制例外")

        sampler.collect = _broken_collect  # type: ignore[method-assign]
        result = sampler.run(ctx)
        assert result == []
        assert any("collect失敗" in note.text for note in ctx.notes)
