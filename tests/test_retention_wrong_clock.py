"""What retention deletes while nobody knows whether the clock is right."""

from __future__ import annotations

import pytest
from click.testing import CliRunner
from test_recording_sessions import HOUR, Host

from procdiag.cli import cli
from procdiag.config import ProcdiagConfig, RetentionConfig
from procdiag.core import util
from procdiag.storage import TABLE_COLUMNS, Storage

DAY = 24 * HOUR
CONFIG = ProcdiagConfig(retention=RetentionConfig(raw="10h", rollup="2d"))
# One row a minute, this long: a little less than CONFIG keeps.
HISTORY = {
    "sys_samples": 9.5 * HOUR,
    "sys_rollup_1m": 47 * HOUR,
    "disk_samples": 47 * HOUR,
}


def _ts(table):
    return "ts_min" if table == "sys_rollup_1m" else "ts"


def _seed(path, end, history=None):
    """Recorded history up to *end*, by a right clock."""
    with Storage(path) as store:
        for table, span in (history or HISTORY).items():
            columns = TABLE_COLUMNS[table]
            first = (end - span) // 60 * 60
            store.conn.executemany(
                f"INSERT INTO {table} VALUES ({','.join('?' * len(columns))})",
                [
                    [first + 60.0 * m if c == _ts(table) else 1 for c in columns]
                    for m in range(int(span / 60))
                ],
            )
        store.conn.commit()


def _left(path, until):
    """Rows of the seeded history still there, by table."""
    with Storage(path, read_only=True) as store:
        return {
            table: store.conn.execute(
                f"SELECT COUNT(*) FROM {table} WHERE {_ts(table)} < ?", (until,)
            ).fetchone()[0]
            for table in HISTORY
        }


@pytest.fixture
def db(tmp_path):
    return str(tmp_path / "d.db")


AHEAD = pytest.mark.parametrize("ahead", [9 * HOUR, 100 * DAY, 5 * 365 * DAY])


@AHEAD
def test_a_recording_started_with_the_clock_ahead_keeps_the_history(
    db, monkeypatch, ahead
):
    host = Host(monkeypatch, ahead)
    end = host.now
    _seed(db, end)
    before = _left(db, end)
    host.boot()
    host.record(db, 600.0, config=CONFIG)
    assert _left(db, end) == before


@AHEAD
def test_boots_that_never_reach_ntp_keep_the_history(db, monkeypatch, ahead):
    host = Host(monkeypatch, ahead)
    end = host.now
    _seed(db, end)
    before = _left(db, end)
    for _ in range(5):
        host.boot()
        host.record(db, 90.0, config=CONFIG)
    assert _left(db, end) == before


def test_a_host_switched_off_for_long_is_pruned_once_ntp_answers(db, monkeypatch):
    host = Host(monkeypatch)
    end = host.now - 100 * DAY
    _seed(db, end)
    host.boot()
    host.record(db, 600.0, config=CONFIG)
    assert _left(db, end) == dict.fromkeys(HISTORY, 0)


def test_a_host_without_ntp_keeps_as_much_as_was_recorded(db, monkeypatch):
    host = Host(monkeypatch)
    monkeypatch.setattr(util, "clock_synchronized", lambda: False)
    end = host.now
    _seed(db, end)
    for _ in range(4):
        host.now += 12 * HOUR
        host.boot()
        host.record(db, HOUR, config=CONFIG)
    kept = HISTORY["sys_samples"] / 60 - _left(db, end)["sys_samples"]
    # 4 more hours were recorded since, and half an hour was free before.  The
    # last hourly run is up to an hour old.
    assert 2.4 * 60 <= kept <= 3.6 * 60


def test_the_size_guard_cuts_by_what_was_recorded(db, monkeypatch):
    host = Host(monkeypatch, 100 * DAY)
    end = host.now
    _seed(db, end, {**HISTORY, "sys_rollup_1m": 20 * DAY, "sys_samples": 30 * HOUR})
    host.boot()
    with Storage(db) as store:
        store.enforce_size_budget(max_bytes=1, min_free_bytes=None)
    left = _left(db, end)
    assert left["sys_samples"] / 60 == pytest.approx(6, abs=0.1)
    assert left["sys_rollup_1m"] / 60 / 24 == pytest.approx(14, abs=0.1)


def _prune(db, *args):
    result = CliRunner().invoke(cli, ["prune", "--db", db, *args])
    assert result.exit_code == 0, result.output
    return result.output


def test_prune_with_the_clock_ahead_keeps_the_history_and_says_so(db, monkeypatch):
    host = Host(monkeypatch, 100 * DAY)
    end = host.now
    _seed(db, end)
    before = _left(db, end)
    host.boot()
    assert "時計が合っているか確かめられない" in _prune(db)
    assert _left(db, end) == before


def test_prune_by_a_clock_known_to_be_right_deletes_what_expired(db, monkeypatch):
    host = Host(monkeypatch)
    end = host.now - 100 * DAY
    _seed(db, end)
    host.boot()
    host.sleep(600.0)
    assert "確かめられない" not in _prune(db)
    assert _left(db, end) == dict.fromkeys(HISTORY, 0)


class _Libc:
    """A libc whose ``adjtimex`` fills in what the kernel would."""

    def __init__(self, state, maxerror):
        self.state, self.maxerror = state, maxerror

    def adjtimex(self, timex):
        timex[3] = self.maxerror
        return self.state


@pytest.mark.parametrize(
    "libc, known",
    [
        (_Libc(0, 136_934), True),  # a PC with NTP
        (_Libc(5, 16_000_000), False),  # after boot, before NTP answers
        (_Libc(-1, 0), False),  # the call is refused
        (object(), False),  # no such call
    ],
)
def test_the_clock_is_known_to_be_right_by_the_kernels_largest_error(
    monkeypatch, libc, known
):
    monkeypatch.undo()  # the fixture that stands in for the function
    monkeypatch.setattr(util.ctypes, "CDLL", lambda _: libc)
    assert util.clock_synchronized() is known
