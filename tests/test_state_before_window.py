"""A problem that began before the diagnosed period and goes on is still reported.

``check`` looks at the hours with raw samples (48 by default) and ``compare`` at
two periods.  A mount that turned read-only or a unit that failed before such a
period leaves no change inside it, and the host is no healthier for that.
"""

from __future__ import annotations

import json
import time
from datetime import datetime

import pytest
from click.testing import CliRunner
from synth import add_sys_baseline, disk_row, make_db
from test_process_identity import _recording as _process_recording
from test_rules_v4 import _POLL, _record_session, _unit

from procdiag.cli import cli

_GB = 1024**3
_HOUR = 3600.0
_HOURS = 72


def _recording(directory, fill):
    """72 hours of recording, with the raw samples of the last 48 left."""
    start = time.time() - _HOURS * _HOUR
    store = make_db(directory, hours=_HOURS)
    add_sys_baseline(store, hours=_HOURS, start_ts=start)
    fill(store, start)
    store.flush(reason="synth")
    store.conn.execute(
        "DELETE FROM sys_samples WHERE ts < ?", (time.time() - 48 * _HOUR,)
    )
    store.conn.commit()
    path = store.path
    store.close()
    return path


def _json(*args):
    result = CliRunner().invoke(cli, [*map(str, args), "--format", "json"])
    assert not result.stderr
    return result.exit_code, json.loads(result.stdout)


def _check(db, rule):
    return _json("check", "--db", db, "--only", rule)


def _compare(db, rule):
    """The first 24 hours of *db* against its last 24."""
    now = time.time()
    before, after = (
        datetime.fromtimestamp(now - h * _HOUR).isoformat() for h in (48, 24)
    )
    code, data = _json(
        *("compare", "--db", db, "--before", f"..{before}", "--after", f"{after}.."),
        *("--only", rule),
    )
    return code, [(r["subject"], r["verdict"]) for r in data["rows"]]


def _mount(mount, read_only, **columns):
    """Hourly rows of *mount*; ``read_only(hour)`` tells its state."""

    def fill(store, start):
        store.buffer(
            "disk_samples",
            [
                disk_row(
                    ts=start + h * _HOUR,
                    mountpoint=mount,
                    total=500 * _GB,
                    used=200 * _GB,
                    read_only=int(read_only(h)),
                    **{k: v(h) for k, v in columns.items()},
                )
                for h in range(_HOURS)
            ],
        )

    return fill


class TestReadOnlyMount:
    def test_a_mount_read_only_since_before_the_window_is_critical(self, tmp_path):
        db = _recording(tmp_path, _mount("/data", lambda h: h >= 10))
        switched = time.time() - (_HOURS - 10) * _HOUR

        code, data = _check(db, "FS-READONLY-01")

        (f,) = data["findings"]
        assert (code, f["subject"], f["severity"]) == (1, "/data", "critical")
        assert f["evidence"]["switched_at"] == pytest.approx(switched, abs=60)
        assert f["evidence"]["still_read_only"] is True
        when = datetime.fromtimestamp(f["evidence"]["switched_at"])
        assert when.strftime("%m-%d %H:%M") in f["summary"]

    def test_compare_does_not_call_it_resolved(self, tmp_path):
        db = _recording(tmp_path, _mount("/data", lambda h: h >= 10))

        assert _compare(db, "FS-READONLY-01") == (1, [("/data", "unchanged")])

    @pytest.mark.parametrize("repaired", [20, 50], ids=["before", "in-the-window"])
    def test_a_mount_writable_again_is_not_reported(self, tmp_path, repaired):
        db = _recording(tmp_path, _mount("/data", lambda h: 10 <= h < repaired))

        assert _check(db, "FS-READONLY-01")[1]["findings"] == []
        assert _compare(db, "FS-READONLY-01") == (0, [("/data", "resolved")])

    def test_a_mount_that_never_was_writable_is_meant_to_be_so(self, tmp_path):
        db = _recording(tmp_path, _mount("/media/cdrom", lambda h: True))

        assert _check(db, "FS-READONLY-01")[1]["findings"] == []

    def test_a_write_protected_card_put_in_before_the_window_is_no_switch(
        self, tmp_path
    ):
        card = _mount(
            "/media/usb",
            lambda h: h >= 10,
            fs_uuid=lambda h: "stick" if h < 10 else "card",
        )

        assert _check(_recording(tmp_path, card), "FS-READONLY-01")[1]["findings"] == []

    def test_a_card_put_in_for_a_stick_that_had_failed_is_no_switch(self, tmp_path):
        card = _mount(
            "/media/usb",
            lambda h: h >= 10,
            fs_uuid=lambda h: "stick" if h < 15 else "card",
        )

        assert _check(_recording(tmp_path, card), "FS-READONLY-01")[1]["findings"] == []

    def test_a_later_recording_that_starts_read_only_does_not_resolve_it(
        self, tmp_path
    ):
        before = _recording(tmp_path / "a", _mount("/data", lambda h: h >= 10))
        after = _recording(tmp_path / "b", _mount("/data", lambda h: True))

        code, data = _json("compare", before, after, "--only", "FS-READONLY-01")

        (row,) = data["rows"]
        assert (code, row["verdict"]) == (3, "not_evaluable")


_UNIT = "collector.service"


def _polls(monkeypatch, *runs):
    """Runs of the recorder, one after the other, each polling one service.

    A run is ``(first hour, last hour, failed)``; ``failed(hour)`` tells its state.
    """

    def fill(store, start):
        for first, last, failed in runs:
            store.conn.execute(
                "INSERT INTO sessions (started_ts, boot_time) VALUES (?, ?)",
                (start + first * _HOUR - 1, start - 999),
            )
            hours = [
                first + k * _POLL / _HOUR for k in range(round((last - first) * 12))
            ]
            states = [
                _unit(0, state="failed", Result="signal") if failed(h) else _unit(0)
                for h in hours
            ]
            _record_session(
                store,
                monkeypatch,
                [{_UNIT: state} for state in states],
                start=start + first * _HOUR,
            )

    return fill


def _old_recording(*events):
    """What 0.7.0 recorded: the change to failed, and never the end of it."""

    def fill(store, start):
        for h in (0, *(h for h, kind in events if kind == "failed_at_start")):
            store.conn.execute(
                "INSERT INTO sessions (started_ts, boot_time) VALUES (?, ?)",
                (start + h * _HOUR - 1, start - 999),
            )
        store.buffer(
            "service_events",
            [(start + h * _HOUR, _UNIT, kind, 0, "signal") for h, kind in events],
        )

    return fill


class TestFailedUnit:
    @pytest.mark.parametrize("since", [0, 10], ids=["at-start", "while-recording"])
    def test_a_unit_failed_since_before_the_window_is_a_warning(
        self, tmp_path, monkeypatch, since
    ):
        db = _recording(tmp_path, _polls(monkeypatch, (0, 72, lambda h: h >= since)))

        code, data = _check(db, "SERVICE-RESTART-01")

        (f,) = data["findings"]
        assert (code, f["subject"], f["severity"]) == (1, _UNIT, "warning")
        assert "failed のまま" in f["summary"] and "signal" in f["summary"]
        assert f["evidence"]["still_failed"] is True
        assert f["evidence"]["failed_count"] == 0

    def test_compare_does_not_call_it_resolved(self, tmp_path, monkeypatch):
        db = _recording(tmp_path, _polls(monkeypatch, (0, 72, lambda h: h >= 10)))

        assert _compare(db, "SERVICE-RESTART-01") == (1, [(_UNIT, "unchanged")])

    @pytest.mark.parametrize("repaired", [20, 50], ids=["before", "in-the-window"])
    def test_a_unit_that_runs_again_is_not_reported(
        self, tmp_path, monkeypatch, repaired
    ):
        db = _recording(
            tmp_path, _polls(monkeypatch, (0, 72, lambda h: 10 <= h < repaired))
        )

        code, data = _check(db, "SERVICE-RESTART-01")

        assert (code, data["findings"], data["unjudged_rules"]) == (0, [], [])
        assert _compare(db, "SERVICE-RESTART-01") == (0, [(_UNIT, "resolved")])

    def test_a_unit_that_runs_when_the_recorder_starts_again_is_not_reported(
        self, tmp_path, monkeypatch
    ):
        db = _recording(
            tmp_path,
            _polls(monkeypatch, (0, 30, lambda h: h >= 10), (31, 72, lambda h: False)),
        )

        code, data = _check(db, "SERVICE-RESTART-01")

        assert (code, data["findings"], data["unjudged_rules"]) == (0, [], [])

    def test_a_recording_that_cannot_tell_says_so(self, tmp_path):
        db = _recording(tmp_path, _old_recording((10, "failed")))

        code, data = _check(db, "SERVICE-RESTART-01")

        assert (code, data["findings"]) == (0, [])
        assert data["unjudged_rules"] == ["SERVICE-RESTART-01"]
        assert any(_UNIT in note for note in data["quality"]["notes"])
        assert _compare(db, "SERVICE-RESTART-01") == (3, [(_UNIT, "not_evaluable")])

    def test_a_failure_an_earlier_recorder_saw_is_not_in_doubt(self, tmp_path):
        """The one running now found the unit not failed when it started."""
        other = "other.service"

        def fill(store, start):
            _old_recording((10, "failed"), (40, "failed_at_start"))(store, start)
            store.flush(reason="synth")
            store.conn.execute(
                "UPDATE service_events SET unit = ? WHERE kind = 'failed_at_start'",
                (other,),
            )

        _, data = _check(_recording(tmp_path, fill), "SERVICE-RESTART-01")

        assert [f["subject"] for f in data["findings"]] == [other]
        assert data["unjudged_rules"] == []


class TestPowerLostForDays:
    """The host lost power, and was off for longer than the raw samples are kept."""

    @staticmethod
    def _after_power_loss(directory, *, up, stopped=None):
        """10 hours of recording, 60 hours off, then *up* hours; raw rows of 48 h."""
        now = time.time()
        back = now - up * _HOUR
        lost = back - 60 * _HOUR
        store = make_db(directory)
        for first, last in ((lost - 10 * _HOUR, lost), (back, now)):
            add_sys_baseline(store, hours=(last - first) / _HOUR, start_ts=first)
        store.conn.executemany(
            "INSERT INTO sessions (started_ts, boot_time, last_alive_ts, stopped_ts)"
            " VALUES (?, ?, ?, ?)",
            [
                (lost - 10 * _HOUR - 0.3, lost - 11 * _HOUR, lost, stopped and lost),
                (back - 0.3, back - 40, now, None),
            ],
        )
        store.conn.execute("DELETE FROM sys_samples WHERE ts < ?", (now - 48 * _HOUR,))
        store.conn.commit()
        path = store.path
        store.close()
        return path

    def test_check_reports_the_restart_its_window_begins_with(self, tmp_path):
        db = self._after_power_loss(tmp_path, up=5)

        code, data = _check(db, "UNCLEAN-SHUTDOWN-01")

        (f,) = data["findings"]
        assert (code, f["subject"], f["severity"]) == (1, "host", "warning")
        assert f["evidence"]["count"] == 1

    def test_a_clean_stop_is_not_reported(self, tmp_path):
        db = self._after_power_loss(tmp_path, up=5, stopped=True)

        assert _check(db, "UNCLEAN-SHUTDOWN-01")[1]["findings"] == []

    def test_a_restart_hours_before_the_window_is_not_reported(self, tmp_path):
        db = self._after_power_loss(tmp_path, up=60)

        assert _check(db, "UNCLEAN-SHUTDOWN-01")[1]["findings"] == []


class TestFdLimitReached:
    """A program that leaks file descriptors stops growing at its limit."""

    _LIMIT = 1024

    def _db(self, directory, *processes, limit=_LIMIT, hours=30):
        """*processes* are ``(pid, first hour, last hour, fds)``, of one program."""
        store, (proc_id,) = _process_recording(
            directory,
            hours,
            [("gateway", "/opt/gateway")],
            lambda h: [
                (0, pid, 10_000_000, int(fds(h)), 10)
                for pid, first, last, fds in processes
                if first <= h < last
            ],
        )
        store.set_proc_fd_limits(proc_id, limit, 4 * limit)
        store.flush(reason="synth")
        path = store.path
        store.close()
        return path

    @staticmethod
    def _leak(h):
        """100 an hour, until nothing more can be opened after 10 hours."""
        return min(1024, 24 + 100 * h)

    def test_a_process_at_its_limit_is_critical(self, tmp_path):
        db = self._db(tmp_path, (77, 0, 30, self._leak))

        code, data = _check(db, "FD-LEAK-01")

        (f,) = data["findings"]
        assert (code, f["subject"], f["severity"]) == (1, "gateway", "critical")
        assert "上限" in f["summary"] and "1024" in f["summary"]
        assert "増加中" not in f["proposal"] and "日後に到達" not in f["proposal"]

    @pytest.mark.parametrize(
        ("hours", "verdict"), [(9, "worse"), (12, "unchanged")], ids=["before", "after"]
    )
    def test_compare_does_not_call_it_resolved(self, tmp_path, hours, verdict):
        """The first period ends before, or after, the leak reaches the limit."""
        before = self._db(tmp_path / "a", (77, 0, hours, self._leak), hours=hours)
        after = self._db(tmp_path / "b", (77, 0, 12, lambda h: 1024), hours=12)

        code, data = _json("compare", before, after, "--only", "FD-LEAK-01")

        (row,) = data["rows"]
        assert (code, row["verdict"]) == (1, verdict)

    def test_a_restarted_program_that_leaks_again_is_reported(self, tmp_path):
        db = self._db(
            tmp_path,
            (77, 0, 24, self._leak),
            (78, 24, 30, lambda h: self._leak(h - 24)),
        )

        (f,) = _check(db, "FD-LEAK-01")[1]["findings"]

        assert f["severity"] == "warning"
        assert f["evidence"]["slope_fd_per_h"] == pytest.approx(100, rel=0.05)

    @pytest.mark.parametrize(
        ("limit", "processes"),
        [
            pytest.param(
                1024,
                [(77, 0, 15, _leak.__func__), (78, 15, 30, lambda h: 24)],
                id="restarted",
            ),
            pytest.param(
                1024,
                [(77, 0, 30, lambda h: 24 if h > 15 else min(1024, 24 + 100 * h))],
                id="closed-them-itself",
            ),
            pytest.param(65536, [(77, 0, 30, lambda h: 1024)], id="far-from-limit"),
            pytest.param(
                5, [(77, 0, 30, lambda h: 5)], id="sandbox-that-may-open-no-more"
            ),
            pytest.param(
                1024,
                [(77, 0, 30, lambda h: min(2000, 100 + 150 * h))],
                id="raised-its-limit-after-it-was-read",
            ),
        ],
    )
    def test_a_process_that_can_open_files_is_not_reported(
        self, tmp_path, limit, processes
    ):
        db = self._db(tmp_path, *processes, limit=limit)

        assert _check(db, "FD-LEAK-01")[1]["findings"] == []

    def test_the_worker_at_its_limit_stands_for_the_program(self, tmp_path):
        db = self._db(
            tmp_path,
            (77, 0, 30, lambda h: 1024),
            (78, 0, 30, lambda h: 30 + 10 * h),
        )

        (f,) = _check(db, "FD-LEAK-01")[1]["findings"]

        assert (f["severity"], f["evidence"]["pid"]) == ("critical", 77)
