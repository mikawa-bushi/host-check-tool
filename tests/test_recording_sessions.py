"""One recorder per DB, a session start that follows the clock, and exec."""

import signal
import time
import types

import psutil
import pytest

import procdiag.recorder as recorder_mod
import procdiag.storage as storage_mod
from procdiag.config import ProcdiagConfig, RetentionConfig
from procdiag.core import util
from procdiag.core.result import Capability
from procdiag.core.sampler import RunContext, SampleBatch
from procdiag.diagnosis.engine import Engine
from procdiag.recorder import Recorder
from procdiag.samplers.process import ProcessSampler
from procdiag.storage import TABLE_COLUMNS, Storage, make_row

HOUR = 3600.0


class PowerCut(BaseException):
    pass


class Host:
    """A host whose clock is *ahead* seconds off at every boot until NTP sets it."""

    def __init__(self, monkeypatch, ahead=0.0):
        self.now, self.up, self.ahead, self.off = (
            time.time() - 6 * HOUR,
            0.0,
            ahead,
            0.0,
        )
        self.suspended, self.suspends = 0.0, {}
        fake = types.SimpleNamespace(
            time=lambda: self.now + self.off,
            monotonic=lambda: self.up,
            CLOCK_BOOTTIME=time.CLOCK_BOOTTIME,
            clock_gettime=lambda _: self.up + self.suspended,
            localtime=time.localtime,
            strftime=time.strftime,
        )
        monkeypatch.setattr(storage_mod, "time", fake)
        monkeypatch.setattr(recorder_mod, "time", fake)
        monkeypatch.setattr(
            psutil,
            "boot_time",
            lambda: float(int(self.now + self.off - self.up - self.suspended)),
        )
        monkeypatch.setattr(util, "clock_synchronized", lambda: self.ntp_set)

    @property
    def ntp_set(self):
        return self.up > 160.0

    def boot(self):
        self.up, self.off = 40.0, self.ahead

    def sleep(self, seconds):
        self.now += max(seconds, 0.01)
        self.up += max(seconds, 0.01)
        for at in [at for at in self.suspends if self.up >= at]:
            self.now += self.suspends[at]
            self.suspended += self.suspends.pop(at)
        if self.ntp_set:
            self.off = 0.0

    def record(
        self,
        path,
        seconds,
        *,
        kernel_log=None,
        cut=False,
        config=None,
        setup=lambda ctx: None,
    ):
        end, last = self.now + seconds, self.up + seconds + 60.0

        def sleep(s):
            self.sleep(s)
            if cut and self.now > end:
                raise PowerCut
            if self.up > last:
                pytest.fail("the recording did not stop after its duration")

        def system(ctx):
            row = {**dict.fromkeys(TABLE_COLUMNS["sys_samples"], 0)}
            row["ts"] = self.now + self.off
            return [SampleBatch("sys_samples", [make_row("sys_samples", **row)])]

        def sampler(run, **attrs):
            return types.SimpleNamespace(
                name="fake",
                run=run,
                setup=setup,
                last_snapshot=None,
                **attrs,
            )

        samplers = {"system": sampler(system)}
        if kernel_log is not None:
            samplers["kernel_log"] = sampler(
                kernel_log, capability=Capability.KERNEL_LOG
            )
        storage = Storage(path)
        rec = Recorder(
            config or ProcdiagConfig(),
            storage=storage,
            samplers=samplers,
            duration=None if cut else seconds,
            clock=lambda: self.up,
            sleep=sleep,
            trigger=types.SimpleNamespace(observe=lambda *_: None),
            selfmeter=types.SimpleNamespace(
                factor=1.0, update=lambda _: None, sample=lambda: (0, 0)
            ),
        )
        try:
            assert rec.run() == 0
        except PowerCut:
            pass
        finally:
            storage.close()


def _diagnose(path, rule):
    with Storage(path, read_only=True) as store:
        return Engine(ProcdiagConfig()).run(store, only=[rule])


CLOCKS = pytest.mark.parametrize(
    "ahead", [0.0, 9 * HOUR, -9 * HOUR, -5 * 365 * 24 * HOUR]
)


@CLOCKS
def test_a_power_cut_shows_whatever_the_clock_said_at_boot(
    tmp_path, monkeypatch, ahead
):
    host, db = Host(monkeypatch, ahead), str(tmp_path / "d.db")
    host.boot()
    host.record(db, 2 * HOUR, cut=True)
    host.boot()
    host.record(db, 2 * HOUR)
    found = _diagnose(db, "UNCLEAN-SHUTDOWN-01").findings
    assert [f.subject for f in found] == ["host"]


@CLOCKS
def test_a_restart_without_a_reboot_is_no_power_cut(tmp_path, monkeypatch, ahead):
    host, db = Host(monkeypatch, ahead), str(tmp_path / "d.db")
    host.boot()
    host.record(db, HOUR, cut=True)
    host.record(db, HOUR)
    found = _diagnose(db, "UNCLEAN-SHUTDOWN-01").findings
    assert [f.subject for f in found] == ["procdiag"]


@CLOCKS
def test_kernel_errors_show_whatever_the_clock_said_at_boot(
    tmp_path, monkeypatch, ahead
):
    host, db = Host(monkeypatch, ahead), str(tmp_path / "d.db")
    reads = []

    def kernel_log(ctx):
        reads.append(1)
        ts = host.now + host.off
        rows = [(ts, "io_error", "I/O error, dev sda")] if len(reads) == 10 else []
        return [SampleBatch("kernel_events", rows)]

    host.boot()
    host.record(db, 2 * HOUR, kernel_log=kernel_log)
    found = _diagnose(db, "KERNEL-ERROR-01").findings
    assert [f.rule_id for f in found] == ["KERNEL-ERROR-01"]


def test_what_a_session_could_not_observe_stays_with_it(tmp_path, monkeypatch):
    host, db = Host(monkeypatch, 9 * HOUR), str(tmp_path / "d.db")
    failing = types.SimpleNamespace(
        run=lambda ctx: ctx.lacks(Capability.KERNEL_LOG, "読めない") or [],
        setup=lambda ctx: None,
        capability=Capability.KERNEL_LOG,
    )
    host.boot()
    host.record(db, HOUR, kernel_log=failing.run)
    host.boot()
    host.record(db, HOUR, kernel_log=lambda ctx: [])
    with Storage(db, read_only=True) as store:
        first, second = [r["started_ts"] for r in store.sessions()]
        periods = [p for p in store.unobserved_periods() if p.reason == "読めない"]
    assert [(p.start_ts <= first, p.end_ts) for p in periods] == [(True, second)]


def test_short_recordings_keep_the_retention(tmp_path, monkeypatch):
    host, db = Host(monkeypatch), str(tmp_path / "d.db")
    config = ProcdiagConfig(retention=RetentionConfig(raw="1h"))
    for _ in range(6):
        host.boot()
        host.record(db, HOUR / 2, config=config)
    with Storage(db, read_only=True) as store:
        first, last = store.time_bounds("sys_samples")
    assert last - first < 2 * HOUR


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_a_stop_while_the_recording_starts_is_no_power_cut(
    tmp_path, monkeypatch, signum
):
    def killed(*_):
        raise PowerCut

    host, db = Host(monkeypatch), str(tmp_path / "d.db")
    before = signal.signal(signum, killed)
    try:
        host.boot()
        host.record(db, HOUR, setup=lambda ctx: signal.raise_signal(signum))
        assert signal.getsignal(signum) is killed
    finally:
        signal.signal(signum, before)
    host.boot()
    host.record(db, HOUR)
    assert _diagnose(db, "UNCLEAN-SHUTDOWN-01").findings == []


@pytest.mark.parametrize("seconds", [30, 240, 290, 310, 1200])
def test_a_suspend_counts_as_time_not_recorded(tmp_path, monkeypatch, seconds):
    host, db = Host(monkeypatch), str(tmp_path / "d.db")
    host.boot()
    host.suspends = {600.0: seconds, 1500.0: seconds}
    host.record(db, HOUR)
    with Storage(db, read_only=True) as store:
        quality = Engine(ProcdiagConfig()).run(store).quality
    # A hole next to 1-minute rows is known to the minute.
    assert quality.gap_seconds == pytest.approx(
        2 * seconds, abs=3 if seconds < 300 else 120
    )


def test_a_second_recorder_on_the_same_db_does_not_start(tmp_path, caplog):
    db = str(tmp_path / "d.db")
    results = []

    def recorder(**kwargs):
        config = ProcdiagConfig(db_path=db)
        return Recorder(config, samplers={}, duration=0.05, **kwargs)

    assert recorder(on_start=lambda: results.append(recorder().run())).run() == 0
    assert results == [1]
    assert "別の procdiag が記録中" in caplog.text
    with Storage(db, read_only=True) as store:
        assert len(store.sessions()) == 1
    assert recorder().run() == 0


@pytest.mark.parametrize("link_a_folder", [False, True])
def test_a_second_recorder_through_a_symlink_does_not_start(
    tmp_path, caplog, link_a_folder
):
    (tmp_path / "data").mkdir()
    db = tmp_path / "data" / "d.db"
    if link_a_folder:
        (tmp_path / "link").symlink_to(tmp_path / "data")
        linked = tmp_path / "link" / "d.db"
    else:
        linked = tmp_path / "link.db"
        linked.symlink_to(db)
    results = []

    def recorder(path, **kwargs):
        config = ProcdiagConfig(db_path=str(path))
        return Recorder(config, samplers={}, duration=0.05, **kwargs)

    first = recorder(linked, on_start=lambda: results.append(recorder(db).run()))
    assert first.run() == 0
    assert results == [1]
    assert "別の procdiag が記録中" in caplog.text


class _Proc:
    """The process of PID 7, as psutil shows it."""

    def __init__(self, monkeypatch):
        self.name, self.cmdline = "sh", ["sh", "/entrypoint.sh"]
        real = psutil.Process()
        monkeypatch.setattr(psutil, "pids", lambda: [real.pid])
        monkeypatch.setattr(psutil.Process, "name", lambda _: self.name)
        monkeypatch.setattr(psutil.Process, "cmdline", lambda _: self.cmdline)
        self.programs = []
        self.sampler = ProcessSampler(self._resolve)

    def _resolve(self, name, hash12, sample, ts):
        key = (name, hash12)
        if key not in self.programs:
            self.programs.append(key)
        return self.programs.index(key)

    def scan_a_minute(self):
        """The program of each scan of the next minute."""
        ctx = RunContext(ProcdiagConfig())
        return [
            self.programs[self.sampler.collect(ctx)[0].rows[0][1]][0] for _ in range(6)
        ]


def test_a_process_that_execs_another_program_is_recorded_as_that(monkeypatch):
    proc = _Proc(monkeypatch)
    assert set(proc.scan_a_minute()) == {"sh"}
    proc.name, proc.cmdline = "python3", ["python3", "app.py"]
    assert set(proc.scan_a_minute()) == {"python3"}


@pytest.mark.parametrize("cmdline", [["sh", "/entrypoint.sh"], []])
def test_a_process_that_only_renames_itself_stays_the_same(monkeypatch, cmdline):
    proc = _Proc(monkeypatch)
    proc.cmdline = cmdline
    proc.scan_a_minute()
    proc.name = "worker: idle"
    assert set(proc.scan_a_minute()) == {"sh"}
