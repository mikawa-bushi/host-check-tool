"""The period a rule is judged on when nobody chose one, and what is said when
it is too short.

Raw samples go after ``retention.raw``; the minute rollups stay for months.  A
rule that reads only rollups is not limited to the hours the raw samples cover,
and a wait ("あと N 時間") is promised only where recording on makes it come true.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone

import pytest
from click.testing import CliRunner
from synth import make_db

from procdiag.cli import cli
from procdiag.storage import TABLE_COLUMNS, make_row

_H = 3600.0
_MiB = 1024**2
_GiB = 1024**3
# Monday 2026-11-02 00:00 UTC.
_DAY0 = datetime(2026, 11, 2, tzinfo=timezone.utc).timestamp()


@pytest.fixture(autouse=True)
def utc_host(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def _row(table, **known):
    return make_row(table, **{**dict.fromkeys(TABLE_COLUMNS[table]), **known})


def _recording(directory, days, *, raw_hours=48.0, dirs=False):
    """A DB with one stretch a day, ``(day, first hour, hours, pressure)``.

    A day with pressure has 30 minutes of it, with swap-out, in the middle.
    Raw samples are kept for the last *raw_hours* before the end.
    """
    directory.mkdir(parents=True, exist_ok=True)
    store = make_db(directory)
    day, first, hours, _ = days[-1]
    raw_from = _DAY0 + day * 24 * _H + (first + hours - raw_hours) * _H
    proc = store.proc_id_for("app", "hash", "app", _DAY0)
    rows = {t: [] for t in ("sys_rollup_1m", "sys_samples", "proc_samples")}
    rows.update({t: [] for t in ("proc_counts", "proc_pid_rollup_1m", "dir_samples")})
    for day, first, hours, pressure in days:
        start = _DAY0 + (day * 24 + first) * _H
        middle = int(hours * 30)
        for m in range(int(hours * 60)):
            ts = start + 60 * m
            hit = pressure and middle <= m < middle + 30
            psi, swap = (20.0, _MiB) if hit else (0.0, 0)
            rows["sys_rollup_1m"].append(
                _row(
                    "sys_rollup_1m",
                    ts_min=ts,
                    cpu_avg=5.0,
                    cpu_max=9.0,
                    psi_mem_max=psi,
                    swap_out_sum=swap,
                )
            )
            rows["proc_pid_rollup_1m"].append(
                _row(
                    "proc_pid_rollup_1m",
                    ts_min=ts,
                    proc_id=proc,
                    pid=100 + day,
                    cpu_avg=1.0,
                    rss_avg=90 * _MiB,
                    fds_max=10,
                    threads_max=4,
                )
            )
            if dirs and m % 30 == 0:
                rows["dir_samples"].append(
                    _row(
                        "dir_samples",
                        ts=ts,
                        path="/srv/data",
                        size_bytes=int(_GiB * (1 + (ts - _DAY0) / (24 * _H))),
                        is_estimate=0,
                    )
                )
            if ts < raw_from:
                continue
            rows["sys_samples"].append(
                _row(
                    "sys_samples",
                    ts=ts,
                    cpu_total=5.0,
                    cpu_max_core=9.0,
                    psi_cpu_some10=0.0,
                    psi_mem_some10=psi,
                    psi_mem_full10=0.0,
                    psi_io_some10=0.0,
                    swap_in=0,
                    swap_out=swap,
                )
            )
            rows["proc_samples"].append(
                _row(
                    "proc_samples",
                    ts=ts,
                    proc_id=proc,
                    pid=100 + day,
                    cpu_pct=1.0,
                    rss=90 * _MiB,
                    num_fds=10,
                    num_threads=4,
                )
            )
            rows["proc_counts"].append(_row("proc_counts", ts=ts, zombies=0))
    for table, values in rows.items():
        store.buffer(table, values)
    store.flush()
    store.close()
    return store.path


def _check(db, *args, config=None):
    extra = ["--config", str(config)] if config else []
    result = CliRunner().invoke(
        cli, ["check", "--db", str(db), "--no-color", *extra, *args]
    )
    assert result.exit_code in (0, 1, 2), result.output
    return result


def _report(db, *args, config=None):
    return json.loads(_check(db, "--format", "json", *args, config=config).stdout)


def _found(report):
    return [f["rule_id"] for f in report["findings"]]


def _waiting(report, rule_id):
    (entry,) = [r for r in report["skipped_rules"] if r["rule_id"] == rule_id]
    return entry


def _waits_line(db, *args, config=None):
    out = _check(db, *args, config=config).output
    return next(line for line in out.splitlines() if line.startswith("  未評価:"))


def _coverage_line(db, *args, config=None):
    out = _check(db, *args, config=config).output
    return next(line for line in out.splitlines() if "評価範囲:" in line)


def _workdays(last, hours=8.0, pressure=lambda day: True):
    """Monday to Friday from 09:00, up to and including day *last*."""
    return [
        (day, 9, hours, pressure(day))
        for day in range(last + 1)
        if day % 7 not in (5, 6)
    ]


class TestPressureOnAPcThatIsOffAtNight:
    @pytest.mark.parametrize("last", [3, 4, 9, 10])
    def test_daily_pressure_is_found_at_the_end_of_a_workday(self, tmp_path, last):
        db = _recording(tmp_path, _workdays(last))
        report = _report(db)
        assert "MEM-PRESSURE-01" in _found(report)

    def test_daily_pressure_is_found_on_monday_morning(self, tmp_path):
        days = [*_workdays(4), (7, 9, 1.0, False)]
        assert "MEM-PRESSURE-01" in _found(_report(_recording(tmp_path, days)))

    def test_the_report_says_which_period_was_judged(self, tmp_path):
        days = [*_workdays(3), (4, 9, 9.0, True)]
        report = _report(_recording(tmp_path, days))
        (note,) = [n for n in report["quality"]["notes"] if "MEM-PRESSURE-01" in n]
        assert "2026-11-04 09:00" in note and "25.0 時間" in note
        assert report["window"]["start"].startswith("2026-11-05")

    def test_a_pc_without_pressure_is_cleared(self, tmp_path):
        report = _report(_recording(tmp_path, _workdays(4, pressure=lambda day: False)))
        assert "MEM-PRESSURE-01" in report["evaluated_rules"]
        assert report["findings"] == [] and report["skipped_rules"] == []

    def test_pressure_that_stopped_days_ago_is_not_reported(self, tmp_path):
        db = _recording(tmp_path, _workdays(10, pressure=lambda day: day < 8))
        report = _report(db)
        assert "MEM-PRESSURE-01" in report["evaluated_rules"]
        assert report["findings"] == []

    def test_an_old_recording_does_not_speak_for_today(self, tmp_path):
        days = [*_workdays(4), (40, 9, 8.0, False)]
        report = _report(_recording(tmp_path, days))
        assert report["findings"] == []
        assert "MEM-PRESSURE-01" not in report["evaluated_rules"]


class TestPressureOnAPcUsedAFewHoursADay:
    def test_daily_pressure_is_found(self, tmp_path):
        db = _recording(tmp_path, _workdays(11, hours=4.0))
        assert "MEM-PRESSURE-01" in _found(_report(db))

    def test_two_bad_days_among_quiet_ones_are_not_chronic(self, tmp_path):
        db = _recording(tmp_path, _workdays(11, 4.0, lambda day: day in (7, 9)))
        report = _report(db)
        assert "MEM-PRESSURE-01" in report["evaluated_rules"]
        assert report["findings"] == []

    def test_a_pc_without_pressure_is_cleared(self, tmp_path):
        db = _recording(tmp_path, _workdays(11, 4.0, lambda day: False))
        assert "MEM-PRESSURE-01" in _report(db)["evaluated_rules"]


class TestRawSamplesKeptForLessThanARuleNeeds:
    @pytest.mark.parametrize("raw_hours", [3, 6, 12, 24, 36])
    def test_daily_pressure_is_found(self, tmp_path, raw_hours):
        days = [(day, 0, 24.0, True) for day in range(5)]
        db = _recording(tmp_path, days, raw_hours=raw_hours)
        assert "MEM-PRESSURE-01" in _found(_report(db))

    @pytest.mark.parametrize("raw_hours", [3, 12])
    def test_rules_on_rollups_and_folders_are_judged(self, tmp_path, raw_hours):
        days = [(day, 0, 24.0, False) for day in range(5)]
        db = _recording(tmp_path, days, raw_hours=raw_hours, dirs=True)
        report = _report(db)
        judged = {"MEM-LEAK-01", "FD-LEAK-01", "THREAD-LEAK-01", "DISK-GROWTH-01"}
        assert judged <= set(report["evaluated_rules"])
        assert _found(report) == ["DISK-GROWTH-01"]

    def test_a_rule_on_raw_samples_says_to_keep_them_longer(self, tmp_path):
        days = [(day, 0, 24.0, False) for day in range(5)]
        db = _recording(tmp_path, days, raw_hours=3)
        assert "ZOMBIE-01 (生データの残る期間に 6.0h 必要、記録は 3.0h)" in _waits_line(
            db
        )
        assert "あと" not in _check(db).output
        assert "retention.raw" in _coverage_line(db)

    def test_a_first_hour_does_not_promise_what_retention_cuts(self, tmp_path):
        config = tmp_path / "config.py"
        config.write_text(
            "from procdiag.config import ProcdiagConfig, RetentionConfig\n"
            "config = ProcdiagConfig(retention=RetentionConfig(raw='3h'))\n"
        )
        db = _recording(tmp_path, [(0, 9, 1.0, False)])
        line = _waits_line(db, config=config)
        assert "MEM-LEAK-01 (あと 5.0h)" in line
        assert "ZOMBIE-01 (生データの残る期間に 6.0h 必要" in line


class TestWhatIsSaidWhenItIsTooShort:
    def test_a_young_recording_still_says_how_long_to_wait(self, tmp_path):
        db = _recording(tmp_path, [(0, 9, 8.0, False)])
        assert "MEM-PRESSURE-01 (あと 16.0h)" in _waits_line(db)
        assert "あと少なくとも 16.0 時間の記録が必要です" in _coverage_line(db)
        assert _waiting(_report(db), "MEM-PRESSURE-01")["within"] is None

    def test_an_hour_a_day_is_not_told_to_wait(self, tmp_path):
        db = _recording(tmp_path, [(day, 9, 1.0, False) for day in range(40)])
        line = _waits_line(db)
        assert "MEM-PRESSURE-01 (直近 14 日に 24.0h 必要、記録は 13.8h)" in line
        assert "あと" not in _check(db).output
        assert "--since" in _coverage_line(db)
        longer = _report(db, "--since", "2026-11-02 00:00")
        assert "MEM-PRESSURE-01" in longer["evaluated_rules"]

    def test_a_chosen_past_period_says_to_widen_it(self, tmp_path):
        db = _recording(tmp_path, [(0, 9, 8.0, False)])
        period = ("--since", "2026-11-02 10:00", "--until", "2026-11-02 10:30")
        out = _check(db, *period).output
        assert "あと" not in out
        assert "MEM-PRESSURE-01 (選んだ期間に 24.0h 必要、記録は 0.5h)" in _waits_line(
            db, *period
        )
        line = _coverage_line(db, *period)
        assert "--since / --until" in line and "retention.raw" not in line
        entry = _waiting(_report(db, *period), "MEM-PRESSURE-01")
        assert entry["within"] == "選んだ期間"

    def test_a_chosen_period_up_to_now_can_wait(self, tmp_path):
        db = _recording(tmp_path, [(0, 9, 8.0, False)])
        for period in (["--since", "2026-11-02 12:00"], ["--until", "2026-11-03"]):
            assert "MEM-PRESSURE-01 (あと" in _waits_line(db, *period)

    def test_the_html_report_says_the_same(self, tmp_path):
        db = _recording(tmp_path, [(0, 9, 8.0, False)])
        period = ("--since", "2026-11-02 10:00", "--until", "2026-11-02 10:30")
        html = _check(db, "--format", "html", *period).output
        assert "あと 23.5 時間" not in html
        assert "選んだ期間に 24.0h 必要、記録は 0.5h" in html

    def test_the_reasoning_in_json_promises_nothing_either(self, tmp_path):
        db = _recording(tmp_path, [(0, 9, 8.0, False)])
        period = ("--since", "2026-11-02 10:00", "--until", "2026-11-02 10:30")
        assert not [
            step for step in _report(db, *period)["reasoning"] if "あと" in step
        ]
