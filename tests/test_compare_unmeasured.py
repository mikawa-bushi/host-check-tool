"""``compare`` never calls a problem solved that the other period did not look at.

A disk that is unplugged, a folder that is no longer watched and raw samples past
their retention leave no finding, just as a repaired one does.
"""

from __future__ import annotations

import json
import time

import pytest
from click.testing import CliRunner
from synth import (
    add_disk_series,
    add_sys_baseline,
    disk_row,
    make_db,
)

from procdiag.cli import cli

_GB = 1024**3
_HOUR = 3600.0
_HOURS = 30


def _recording(directory, fill, *, hours=_HOURS):
    """A DB of *hours* of system samples plus what *fill(store, start)* adds."""
    start = time.time() - hours * _HOUR
    store = make_db(directory, hours=hours)
    add_sys_baseline(store, hours=hours, start_ts=start)
    fill(store, start)
    store.flush(reason="synth")
    path = store.path
    store.close()
    return path


def _compare(before, after, rule):
    args = ["compare", str(before), str(after), "--only", rule, "--format", "json"]
    result = CliRunner().invoke(cli, args)
    assert not result.stderr
    return result.exit_code, json.loads(result.stdout)["rows"]


def _disk(mount, **columns):
    """Hourly rows of one mount: half full, few inodes, writable unless said."""

    def fill(store, start):
        row = dict(
            mountpoint=mount,
            total=100 * _GB,
            used=(20 if mount == "/" else 50) * _GB,  # not one bind-mounted disk
            inodes_total=1000,
            inodes_used=10,
            read_only=0,
        )
        row.update(columns)
        store.buffer(
            "disk_samples",
            [
                disk_row(
                    ts=start + i * _HOUR,
                    **{k: v(i) if callable(v) else v for k, v in row.items()},
                )
                for i in range(_HOURS)
            ],
        )

    return fill


def _folder(path, *, size=5 * _GB, daily=0, estimate=0, hours=_HOURS):
    def fill(store, start):
        store.buffer(
            "dir_samples",
            [
                (
                    start + i * _HOUR,
                    path,
                    None if size is None else int(size + daily / 24 * i),
                    estimate,
                )
                for i in range(hours)
            ],
        )

    return fill


def _all(*fills):
    def fill(store, start):
        for one in fills:
            one(store, start)

    return fill


_ROOT = _disk("/")
_USB = "/mnt/usb"
_LOG = "/var/log"
_OTHER_FOLDER = _folder("/opt")
_GROWING = _folder(_LOG, daily=2 * _GB)

# rule, problem, the same subject repaired, a period that never looked at it
_SUBJECTS = [
    pytest.param(
        "DISK-FULL-01",
        _all(_ROOT, _disk(_USB, used=96 * _GB)),
        _all(_ROOT, _disk(_USB)),
        _ROOT,
        id="full-disk",
    ),
    pytest.param(
        "DISK-INODE-01",
        _all(_ROOT, _disk(_USB, inodes_used=990)),
        _all(_ROOT, _disk(_USB)),
        _ROOT,
        id="inodes",
    ),
    pytest.param(
        "FS-READONLY-01",
        _all(_ROOT, _disk(_USB, read_only=lambda i: int(i > 10))),
        _all(_ROOT, _disk(_USB)),
        _ROOT,
        id="read-only",
    ),
    pytest.param(
        "DISK-GROWTH-01",
        _all(_ROOT, _OTHER_FOLDER, _GROWING),
        _all(_ROOT, _OTHER_FOLDER, _folder(_LOG)),
        _all(_ROOT, _OTHER_FOLDER),
        id="growing-folder",
    ),
    pytest.param(
        "DISK-JOURNAL-01",
        _all(_folder("/var/log/journal/a", size=9 * _GB), _folder("/var/log/journal")),
        _all(_folder("/var/log/journal/a"), _folder("/var/log/journal")),
        _folder("/var/log/journal"),
        id="journal",
    ),
]


@pytest.fixture(autouse=True)
def _small_journal_limit(tmp_path, monkeypatch):
    """The folders above hold 5 GB; only the 9 GB journal is a problem."""
    monkeypatch.chdir(tmp_path)
    tmp_path.chmod(0o755)
    (tmp_path / "config.py").write_text(
        "from procdiag.config import ProcdiagConfig\n"
        "config = ProcdiagConfig(rules={'journal_size_warn_gb': 8})\n"
    )


class TestSubjects:
    @pytest.mark.parametrize("rule, problem, repaired, absent", _SUBJECTS)
    def test_a_subject_not_measured_after_is_not_solved(
        self, tmp_path, rule, problem, repaired, absent
    ):
        code, (row,) = _compare(
            _recording(tmp_path / "a", problem),
            _recording(tmp_path / "b", absent),
            rule,
        )
        assert (row["verdict"], code) == ("not_evaluable", 3)
        assert row["after"]["why"] == "subject_not_observed"

    @pytest.mark.parametrize("rule, problem, repaired, absent", _SUBJECTS)
    def test_the_same_subject_measured_after_is_solved(
        self, tmp_path, rule, problem, repaired, absent
    ):
        code, (row,) = _compare(
            _recording(tmp_path / "a", problem),
            _recording(tmp_path / "b", repaired),
            rule,
        )
        assert (row["verdict"], code) == ("resolved", 0)

    @pytest.mark.parametrize("rule, problem, repaired, absent", _SUBJECTS)
    def test_a_problem_on_a_subject_not_measured_before_is_not_called_new(
        self, tmp_path, rule, problem, repaired, absent
    ):
        code, (row,) = _compare(
            _recording(tmp_path / "a", absent),
            _recording(tmp_path / "b", problem),
            rule,
        )
        assert (row["verdict"], code) == ("not_evaluable", 1)
        assert row["before"]["why"] == "subject_not_observed"

    def test_the_row_names_the_folder_and_not_only_its_mount(self, tmp_path):
        _code, (row,) = _compare(
            _recording(tmp_path / "a", _all(_ROOT, _OTHER_FOLDER, _GROWING)),
            _recording(tmp_path / "b", _all(_ROOT, _OTHER_FOLDER)),
            "DISK-GROWTH-01",
        )
        assert row["subject"] == "/"
        assert _LOG in row["after"]["detail"]

    def test_the_same_filesystem_at_another_mount_point_counts(self, tmp_path):
        """A bind mount added after is listed first; the disk was measured."""
        code, (row,) = _compare(
            _recording(tmp_path / "a", _all(_ROOT, _disk(_USB, used=96 * _GB))),
            _recording(
                tmp_path / "b",
                _all(_ROOT, _disk(_USB, used=40 * _GB), _disk("/u", used=40 * _GB)),
            ),
            "DISK-FULL-01",
        )
        assert (row["verdict"], code) == ("resolved", 0)


class TestPartsTheRuleCouldNotJudge:
    @pytest.mark.parametrize(
        "after",
        [
            pytest.param(_folder(_LOG, size=3 * _GB, estimate=1), id="scans-cut-short"),
            pytest.param(_folder(_LOG, size=None), id="unreadable"),
            pytest.param(_folder(_LOG, hours=5), id="watched-for-5-hours"),
        ],
    )
    def test_a_folder_without_a_daily_rate_is_not_solved(self, tmp_path, after):
        code, (row,) = _compare(
            _recording(tmp_path / "a", _all(_ROOT, _OTHER_FOLDER, _GROWING)),
            _recording(tmp_path / "b", _all(_ROOT, _OTHER_FOLDER, after)),
            "DISK-GROWTH-01",
        )
        assert (row["verdict"], code) == ("not_evaluable", 3)

    def test_a_journal_whose_last_scan_was_cut_short_is_not_solved(self, tmp_path):
        code, (row,) = _compare(
            _recording(tmp_path / "a", _folder("/var/log/journal", size=9 * _GB)),
            _recording(
                tmp_path / "b", _folder("/var/log/journal", size=_GB, estimate=1)
            ),
            "DISK-JOURNAL-01",
        )
        assert (row["verdict"], code) == ("not_evaluable", 3)

    @pytest.mark.parametrize("rule", ["DISK-FULL-01", "DISK-INODE-01"])
    def test_a_disk_that_went_read_only_is_not_solved(self, tmp_path, rule):
        """An I/O error remounts it so; nothing was freed."""
        full = dict(used=96 * _GB, inodes_used=990)
        code, (row,) = _compare(
            _recording(tmp_path / "a", _all(_ROOT, _disk(_USB, **full))),
            _recording(tmp_path / "b", _all(_ROOT, _disk(_USB, read_only=1, **full))),
            rule,
        )
        assert (row["verdict"], code) == ("not_evaluable", 3)

    def test_a_folder_on_a_disk_mounted_late_is_not_solved(self, tmp_path):
        """Its scans from before saw the empty mount point."""

        def mounted_late(store, start):
            row = dict(
                mountpoint=_LOG,
                total=100 * _GB,
                used=5 * _GB,
                inodes_total=1000,
                inodes_used=10,
            )
            store.buffer(
                "disk_samples",
                [disk_row(ts=start + i * _HOUR, **row) for i in range(25, _HOURS)],
            )

        code, rows = _compare(
            _recording(tmp_path / "a", _all(_ROOT, _OTHER_FOLDER, _GROWING)),
            _recording(
                tmp_path / "b", _all(_ROOT, _OTHER_FOLDER, _folder(_LOG), mounted_late)
            ),
            "DISK-GROWTH-01",
        )
        assert ([r["verdict"] for r in rows], code) == (["not_evaluable"], 3)

    def test_a_forecast_not_made_for_one_large_step_is_not_solved(self, tmp_path):
        def growth(daily):
            return lambda store, start: add_disk_series(
                store,
                "/data",
                total=100 * _GB,
                used_start=50 * _GB,
                daily_growth=daily,
                days=_HOURS / 24,
                start_ts=start,
            )

        code, (row,) = _compare(
            _recording(tmp_path / "a", growth(10 * _GB)),
            _recording(
                tmp_path / "b",
                _disk("/data", used=lambda i: (50 if i < 15 else 75) * _GB),
            ),
            "DISK-FULL-01",
        )
        assert (row["verdict"], code) == ("not_evaluable", 3)


def _saturated(*, hours, raw_hours, saturated):
    """A recording of *hours* whose raw samples reach back *raw_hours*."""

    def fill(store, start):
        end = start + hours * _HOUR
        if saturated:
            store.conn.execute(
                "UPDATE sys_samples SET psi_cpu_some10 = 80 WHERE ts BETWEEN ? AND ?",
                (end - 5 * _HOUR, end - 4.5 * _HOUR),
            )
        store.conn.execute(
            "DELETE FROM sys_samples WHERE ts < ?", (end - raw_hours * _HOUR,)
        )
        store.conn.commit()

    return fill


class TestRawSamples:
    @staticmethod
    def _run(tmp_path, *, before, after):
        """Each period is ``(hours recorded, hours of raw samples kept)``."""
        (b_hours, b_raw), (a_hours, a_raw) = before, after
        return _compare(
            _recording(
                tmp_path / "a",
                _saturated(hours=b_hours, raw_hours=b_raw, saturated=True),
                hours=b_hours,
            ),
            _recording(
                tmp_path / "b",
                _saturated(hours=a_hours, raw_hours=a_raw, saturated=False),
                hours=a_hours,
            ),
            "CPU-SATURATION-01",
        )

    def test_a_long_period_with_fewer_raw_hours_is_not_long_enough(self, tmp_path):
        code, (row,) = self._run(tmp_path, before=(48, 48), after=(60, 16))
        assert (row["verdict"], code) == ("not_evaluable", 3)
        assert row["after"]["why"] == "not_recorded"
        assert "16.0 時間" in row["after"]["detail"]

    def test_only_the_raw_hours_of_the_before_period_must_be_covered(self, tmp_path):
        code, (row,) = self._run(tmp_path, before=(90, 24), after=(30, 30))
        assert (row["verdict"], code) == ("resolved", 0)

    def test_the_hourly_purge_does_not_make_equal_recordings_differ(self, tmp_path):
        code, (row,) = self._run(tmp_path, before=(72, 48.9), after=(72, 48.1))
        assert (row["verdict"], code) == ("resolved", 0)


def test_folders_of_one_mount_are_compared_one_by_one(tmp_path):
    """The folder that grew is fixed, and another one of the same disk grows now."""
    app, log = "/var/lib/app", _LOG
    before = _recording(
        tmp_path / "a", _all(_ROOT, _folder(app, daily=2 * _GB), _folder(log))
    )
    after = _recording(
        tmp_path / "b", _all(_ROOT, _folder(app), _folder(log, daily=2 * _GB))
    )

    code, rows = _compare(before, after, "DISK-GROWTH-01")

    assert code == 1
    assert {r["subject"]: r["verdict"] for r in rows} == {app: "resolved", log: "new"}
