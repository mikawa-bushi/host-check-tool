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
