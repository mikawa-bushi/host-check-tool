"""``procdiag usage``: when the recorded host was busy, and with what.

The recordings here are small enough to compute every number by hand.
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest
from click.testing import CliRunner

from procdiag.cli import cli
from procdiag.report import _cols
from procdiag.storage import Storage, make_row

_MB = 1024**2
_GB = 1024**3
_CONFIG = json.dumps({"sampling": {"system_interval": 10.0}})


def _at(clock: str, day: int = 28) -> float:
    return datetime.fromisoformat(f"2026-10-{day} {clock}").timestamp()


def _every(seconds: float, start: str, end: str, day: int = 28):
    """Times from *start* to *end*, both included."""
    first, last = _at(start, day), _at(end, day)
    return [first + seconds * i for i in range(int((last - first) / seconds) + 1)]


class Recording:
    """Writes the rows a recorder writes, and nothing else."""

    def __init__(self, path):
        self.store = Storage(path)
        self.store.set_meta("cpu_count", "4")
        self.store.set_meta("config", _CONFIG)

    def host(self, times, cpu, *, free=8 * _GB, io_wait=0.0, disk=(0, 0)):
        empty = dict.fromkeys(
            ("cpu_max_core", "swap_used", "swap_in", "swap_out", "load1")
            + ("psi_cpu_some10", "psi_mem_some10", "psi_mem_full10", "psi_io_full10")
            + ("self_cpu", "self_rss")
        )
        self.store.buffer(
            "sys_samples",
            [
                make_row(
                    "sys_samples",
                    ts=ts,
                    cpu_total=cpu,
                    mem_used=16 * _GB - free,
                    mem_available=free,
                    psi_io_some10=io_wait,
                    disk_read_bytes=disk[0],
                    disk_write_bytes=disk[1],
                    **empty,
                )
                for ts in times
            ],
        )

    def process(self, times, name, pid, cpu, rss, *, args="", io=(None, None)):
        """*cpu* is in percent of one core, as the recorder stores it."""
        cmdline = f"/usr/bin/{name} {args}".strip()
        proc_id = self.store.proc_id_for(name, cmdline, cmdline, times[0])
        self.store.buffer(
            "proc_samples",
            [
                make_row(
                    "proc_samples",
                    ts=ts,
                    proc_id=proc_id,
                    pid=pid,
                    cpu_pct=cpu,
                    rss=rss,
                    pss=None,
                    num_threads=1,
                    num_fds=None,
                    io_read_delta=io[0],
                    io_write_delta=io[1],
                    rss_file=None,
                )
                for ts in times
            ],
        )

    def close(self, *, rolled_up=False, raw=True):
        self.store.flush()
        if rolled_up:
            self.store.rollup_incremental()
        if not raw:
            for table in ("sys_samples", "proc_samples"):
                self.store.conn.execute(f"DELETE FROM {table}")
            self.store.conn.commit()
        self.store.close()
        return self.store.path


@pytest.fixture
def record(tmp_path):
    return Recording(tmp_path / "usage.db")


@pytest.fixture
def busy(record):
    """09:00 to 09:10 on 4 cores, a compile with a pool of workers from 09:05 on.

    - ``server``: half a core all along, 200 MB, reads 1 MB in each scan.
    - ``pool``: two processes of a full core and 300 MB each, I/O unreadable.
    - ``cc1``: a new process with other arguments in each scan, 80 % of a core,
      50 MB, writes 3 MB.
    """
    first, second = _every(10, "09:00", "09:05"), _every(10, "09:05:10", "09:10")
    record.host(first, 20.0, disk=(_MB, 0))
    record.host(second, 80.0, free=2 * _GB, io_wait=12.5, disk=(2 * _MB, 4 * _MB))
    scans = first + second
    # The first scan of a process that was there before tells of its whole life.
    record.process(scans[:1], "server", 1, 400.0, 200 * _MB)
    record.process(scans[1:], "server", 1, 50.0, 200 * _MB, io=(_MB, 0))
    for pid in (21, 22):
        record.process(second, "pool", pid, 100.0, 300 * _MB)
    for i, ts in enumerate(second):
        args = f"-o {chr(97 + i % 26)}{i // 26}.o"
        record.process([ts], "cc1", 100 + i, 80.0, 50 * _MB, args=args, io=(0, 3 * _MB))
    return record


def _run(db, *args, code=0):
    result = CliRunner().invoke(cli, ["usage", "--db", str(db), *args])
    assert result.exit_code == code, result.output
    return result


def _json(db, *args):
    return json.loads(_run(db, "--format", "json", *args).stdout)


def _by_name(programs):
    return {p["name"]: p for p in programs}


def _line(text, word):
    return next(line for line in text.splitlines() if word in line)


# ---------------------------------------------------------------------------
# The numbers
# ---------------------------------------------------------------------------


def test_the_processes_of_a_program_add_up(busy):
    top = _json(busy.close())["programs"]
    by_cpu = top["by_cpu"]
    assert [p["name"] for p in by_cpu] == ["pool", "server", "cc1"]
    assert [p["cpu_seconds"] for p in by_cpu] == pytest.approx([600, 300, 240])
    assert [p["cpu_cores_avg"] for p in by_cpu] == pytest.approx([1.0, 0.5, 0.4])
    assert [p["seen_seconds"] for p in by_cpu] == pytest.approx([300, 600, 300])
    assert [
        (p["name"], p["mem_max_bytes"] // _MB, p["mem_max_processes"])
        for p in top["by_memory"]
    ] == [("pool", 600, 2), ("server", 200, 1), ("cc1", 50, 1)]


def test_the_io_of_a_program_is_unknown_when_none_of_it_was_readable(busy):
    usage = _json(busy.close())
    by_io = usage["programs"]["by_io"]
    assert [(p["name"], p["io_read_bytes"], p["io_write_bytes"]) for p in by_io] == [
        ("cc1", 0, 90 * _MB),
        ("server", 60 * _MB, 0),
    ]
    pool = _by_name(usage["programs"]["by_cpu"])["pool"]
    assert pool["io_read_bytes"] is None and pool["io_write_bytes"] is None
    assert usage["host_disk_read_bytes"] == (31 + 2 * 30) * _MB
    assert usage["host_disk_write_bytes"] == 4 * 30 * _MB
    # 60 rows of the pool among the 60 + 60 + 30 after the first scan.
    assert "40%" in _line(_run(busy.store.path).stdout, "root")


def test_the_slots_say_how_the_host_went(busy):
    slots = _json(busy.close())["slots"]
    assert [s["start"][11:16] for s in slots] == [f"09:0{i}" for i in range(10)]
    quiet, mixed, loud = slots[0], slots[5], slots[6]
    assert quiet["cpu_avg_pct"] == pytest.approx(20.0)
    assert quiet["mem_available_min_bytes"] == 8 * _GB
    assert quiet["io_wait_max_pct"] == 0.0
    assert quiet["top_program"] == {"name": "server", "cpu_cores_avg": 0.5}
    # One sample of 20 % at 09:05:00, then five of 80 %.
    assert mixed["cpu_avg_pct"] == pytest.approx(70.0)
    assert loud["cpu_avg_pct"] == pytest.approx(80.0)
    assert loud["mem_available_min_bytes"] == 2 * _GB
    assert loud["io_wait_max_pct"] == 12.5
    assert loud["top_program"] == {"name": "pool", "cpu_cores_avg": 2.0}


def test_a_short_peak_shows_in_a_long_slot(record):
    record.host(_every(10, "00:00", "13:59:50"), 10.0)
    record.host(_every(10, "14:31", "14:31:50"), 95.0)
    record.host(_every(10, "14:32", "23:59:50"), 10.0)
    record.host(_every(10, "14:00", "14:30:50"), 10.0)
    usage = _json(record.close())
    assert len(usage["slots"]) == 12
    slot = next(s for s in usage["slots"] if s["start"][11:16] == "14:00")
    assert slot["cpu_avg_pct"] == pytest.approx((119 * 10 + 95) / 120)
    assert slot["cpu_max_minute_pct"] == pytest.approx(95.0)
    assert slot["cpu_max_minute_at"][11:16] == "14:31"


def test_scans_further_apart_weigh_more(record):
    """The recorder slows its scans down when it uses too much CPU itself."""
    record.host(_every(10, "09:00", "09:10"), 50.0)
    often, seldom = _every(10, "09:00", "09:05"), _every(60, "09:06", "09:10")
    record.process(often, "early", 1, 100.0, _MB)
    record.process(seldom, "late", 2, 100.0, _MB)
    by_cpu = _by_name(_json(record.close())["programs"]["by_cpu"])
    assert by_cpu["early"]["cpu_seconds"] == pytest.approx(300)
    assert by_cpu["late"]["cpu_seconds"] == pytest.approx(300)


def test_a_process_too_young_to_be_measured_counts_as_the_others(record):
    """The recorder stores no CPU value for a process younger than a second."""
    times = _every(10, "09:00", "09:10")
    record.host(times, 25.0)
    for i, ts in enumerate(times):
        cpu = 90.0 if i % 2 else None
        record.process([ts], "sh", 100 + i, cpu, _MB, args=f"{chr(97 + i % 26)}")
    by_cpu = _json(record.close())["programs"]["by_cpu"]
    assert [p["name"] for p in by_cpu] == ["sh"]
    assert by_cpu[0]["cpu_cores_avg"] == pytest.approx(0.9)


def test_cpu_that_no_program_explains_is_said(record):
    times = _every(10, "09:00", "09:10")
    record.host(times, 50.0)
    record.process(times, "server", 1, 50.0, _MB)
    assert "短いプロセス" in _line(_run(record.close()).stdout, "ホスト全体 2.00コア")


@pytest.mark.parametrize("folder", ["/srv/", ""])
def test_a_script_is_told_from_another_of_the_same_interpreter(record, folder):
    times = _every(10, "09:00", "09:10")
    record.host(times, 50.0)
    record.process(
        times, "python3", 1, 90.0, _MB, args=f"{folder}train.py --key hunter2"
    )
    record.process(times, "python3", 2, 10.0, _MB, args=f"{folder}web.py")
    text = _run(record.close()).stdout
    assert "python3 train.py" in text and "python3 web.py" in text
    assert "hunter2" not in text


# ---------------------------------------------------------------------------
# The period
# ---------------------------------------------------------------------------


def test_the_default_is_the_last_24_hours_recorded(record):
    for day in (27, 28):
        record.host(_every(60, "00:00", "23:59", day), 10.0 * (day - 26))
    db = record.close()
    usage = _json(db)
    assert usage["period"]["start"][:16] == "2026-10-27T23:59"
    assert usage["period"]["end"][:16] == "2026-10-28T23:59"
    assert "最後の 24 時間" in _line(_run(db).stdout, "期間:")


def test_a_chosen_period_leaves_out_the_rest(busy):
    db = busy.close()
    usage = _json(db, "--since", "2026-10-28 09:02", "--until", "2026-10-28 09:04")
    assert usage["period"]["observed_seconds"] == 110
    by_cpu = usage["programs"]["by_cpu"]
    assert [p["name"] for p in by_cpu] == ["server"]
    assert by_cpu[0]["cpu_cores_avg"] == pytest.approx(0.5)
    assert {s["cpu_avg_pct"] for s in usage["slots"]} == {20.0}


def test_an_unrecorded_time_is_not_an_idle_time(record):
    for start, end in (("09:00", "10:00"), ("12:00", "13:00")):
        times = _every(10, start, end)
        record.host(times, 50.0)
        record.process(times, "server", 1, 200.0, _MB)
    db = record.close()
    args = ("--since", "2026-10-28 09:00", "--until", "2026-10-28 15:00")
    usage = _json(db, *args)
    assert usage["period"]["observed_seconds"] == pytest.approx(2 * 3600, abs=20)
    assert [(g["start"][11:16], g["end"][11:16]) for g in usage["period"]["gaps"]] == [
        ("10:00", "12:00"),
        ("13:00", "15:00"),
    ]
    empty = next(s for s in usage["slots"] if s["start"][11:16] == "11:00")
    assert empty["cpu_avg_pct"] is None and empty["top_program"] is None
    assert usage["programs"]["by_cpu"][0]["cpu_cores_avg"] == pytest.approx(2.0)

    text = _run(db, *args).stdout
    recorded = _line(text, "記録できた時間")
    assert "2時間" in recorded and "6時間" in recorded
    assert "暇だったという意味ではありません" in _line(text, "記録の無い時間")
    assert "2026-10-28 12:00 (2時間)" in _line(text, "2026-10-28 10:00 〜")
    assert "2026-10-28 15:00 (2時間)" in _line(text, "2026-10-28 13:00 〜")
    assert "記録なし" in _line(text, "11:00 ")


def test_a_slot_recorded_in_part_says_so(record):
    record.host(_every(10, "09:00", "10:20"), 50.0)
    record.host(_every(10, "13:00", "16:00"), 50.0)
    text = _run(record.close()).stdout
    assert "(記録は20分)" in _line(text, "  10:00 ")
    assert "記録は" not in _line(text, "  14:00 ")


def test_a_recording_of_one_sample_has_data(record):
    record.host([_at("09:00")], 30.0)
    line = _line(_run(record.close()).stdout, "  09:00 ")
    assert "30%" in line and "記録なし" not in line


def test_times_are_those_of_the_samples_not_of_their_minutes(record):
    """A rollup row carries the start of its minute, before the recording began."""
    for start, end in (("09:00:40", "09:10:40"), ("10:00:50", "10:10:50")):
        times = _every(10, start, end)
        record.host(times, 20.0)
        # Each start scans the processes that are there first: their whole life.
        record.process(times[:1], "server", 1, 400.0, _MB)
        record.process(times[1:], "server", 1, 50.0, _MB)
    usage = _json(record.close(rolled_up=True))
    assert usage["period"]["observed_seconds"] == pytest.approx(1200)
    gap = usage["period"]["gaps"][0]
    assert (gap["start"][11:19], gap["end"][11:19]) == ("09:10:40", "10:00:50")
    server = usage["programs"]["by_cpu"][0]
    assert server["cpu_seconds"] == pytest.approx(600)
    assert server["cpu_cores_avg"] == pytest.approx(0.5)


def test_a_recording_that_stopped_before_the_default_period_shows_the_gap(record):
    record.host(_every(60, "00:00", "09:00", 27), 10.0)
    record.host(_every(60, "20:00", "23:00", 28), 10.0)
    usage = _json(record.close())
    gaps = [(g["start"][8:16], g["end"][8:16]) for g in usage["period"]["gaps"]]
    assert gaps == [("27T23:00", "28T20:00")]


@pytest.mark.parametrize(
    "args, code, said",
    [
        (["--since", "2026-10-28 11:00"], 3, "記録があるのは 2026-10-28 09:00"),
        (["--until", "2026-10-28 08:00"], 3, "指定した期間に記録がありません"),
        (["--since", "yesterday"], 4, "時刻の形式が不正です"),
        (["--since", "2026-10-28 10:00", "--until", "2026-10-28 09:00"], 4, "--since"),
        (["--since", ""], 4, "時刻の形式が不正です"),
        (["--top", "0"], 4, "--top"),
    ],
)
def test_a_period_without_a_record_or_a_wrong_option(busy, args, code, said):
    result = _run(busy.close(), *args, code=code)
    assert said in result.stderr
    assert result.stdout == ""


def test_an_empty_or_a_missing_recording(record, tmp_path):
    assert "記録がありません" in _run(record.close(), code=3).stderr
    _run(tmp_path / "none.db", code=4)


# ---------------------------------------------------------------------------
# What is not known
# ---------------------------------------------------------------------------


@pytest.fixture
def steady(record):
    """``server`` uses half a core and 200 MB from 09:00 to 10:00."""
    times = _every(10, "09:00", "09:59:50")
    record.host(times, 20.0, io_wait=5.0)
    record.process(times, "server", 1, 50.0, 200 * _MB, io=(_MB, 0))
    return record


def test_when_only_the_rollups_are_left(steady):
    db = steady.close(rolled_up=True, raw=False)
    usage = _json(db)
    assert usage["period"]["observed_seconds"] == 3600
    server = usage["programs"]["by_cpu"][0]
    assert server["cpu_cores_avg"] == pytest.approx(0.5)
    assert server["cpu_seconds"] == pytest.approx(1800)
    assert server["seen_seconds"] == 3600
    assert server["mem_max_bytes"] == 200 * _MB
    assert server["io_read_bytes"] is None
    assert usage["programs"]["by_io"] == []
    assert usage["host_disk_read_bytes"] is None
    slot = usage["slots"][0]
    assert slot["cpu_avg_pct"] == pytest.approx(20.0)
    assert slot["io_wait_max_pct"] == 5.0
    assert slot["mem_available_min_bytes"] is None
    text = _run(db).stdout
    assert "1 分ごとの集計" in text
    assert "0B" not in text


def test_rollups_cover_the_time_before_the_raw_samples(steady):
    steady.store.flush()
    steady.store.rollup_incremental()
    for table in ("sys_samples", "proc_samples"):
        cut = (_at("09:30"),)
        steady.store.conn.execute(f"DELETE FROM {table} WHERE ts < ?", cut)
    steady.store.conn.commit()
    usage = _json(steady.close())
    assert usage["period"]["gaps"] == []
    server = usage["programs"]["by_cpu"][0]
    assert server["cpu_cores_avg"] == pytest.approx(0.5)
    assert server["seen_seconds"] == pytest.approx(3600, abs=10)
    # 180 scans, of which the first read before 09:30.
    assert server["io_read_bytes"] == 179 * _MB
    assert any("09:30" in note for note in usage["notes"])


def test_a_recording_of_schema_4(steady):
    """It has no per-process rollup, no oom_kills, no rss_file."""
    conn = steady.store.conn
    steady.store.flush()
    conn.execute("DROP TABLE proc_pid_rollup_1m")
    conn.execute("ALTER TABLE proc_samples DROP COLUMN rss_file")
    conn.execute("ALTER TABLE proc_counts DROP COLUMN oom_kills")
    conn.execute("UPDATE meta SET value='4' WHERE key='schema_version'")
    conn.execute("DELETE FROM meta WHERE key IN ('cpu_count', 'config')")
    conn.executemany(
        "INSERT INTO proc_rollup_1m VALUES (?, 1, 30, 30, 9, 9, NULL, 1)",
        [(ts,) for ts in _every(60, "08:00", "08:59")],
    )
    conn.executemany(
        "INSERT INTO sys_rollup_1m (ts_min, cpu_avg) VALUES (?, 10)",
        [(ts,) for ts in _every(60, "08:00", "08:59")],
    )
    conn.commit()
    usage = _json(steady.close())
    assert usage["cpu_count"] is None
    server = usage["programs"]["by_cpu"][0]
    assert server["cpu_cores_avg"] == pytest.approx(0.4, abs=0.001)
    assert any("少なめ" in note for note in usage["notes"])


def test_what_the_host_cannot_measure_is_not_zero(record):
    times = _every(10, "09:00", "09:10")
    record.host(times, None, free=_GB, io_wait=None, disk=(None, None))
    record.process(times, "mute", 1, None, None)
    db = record.close()
    usage = _json(db)
    slot = usage["slots"][0]
    assert slot["cpu_avg_pct"] is None and slot["io_wait_max_pct"] is None
    assert usage["programs"] == {"by_cpu": [], "by_memory": [], "by_io": []}
    assert " 0%" not in _run(db).stdout


def test_a_recording_without_process_samples(record):
    record.host(_every(10, "09:00", "09:10"), 20.0)
    assert "プロセスの記録がありません" in _run(record.close()).stdout


# ---------------------------------------------------------------------------
# The text
# ---------------------------------------------------------------------------


def test_the_text_says_its_units_and_marks_the_worst_slot(busy):
    text = _run(busy.close()).stdout
    assert "100% = 4 コアすべて" in text
    pool = _line(text.partition("CPU を使ったプログラム")[2], "pool")
    assert pool.split() == ["pool", "1.00コア", "10分", "5分"]
    worst = [line.split()[0] for line in text.splitlines() if "80%*" in line]
    assert worst == ["09:06"]
    # (31 * 20 % + 30 * 80 %) / 61 of 4 cores, and what the programs add up to.
    assert "全プログラムの合計 1.90コア、ホスト全体 1.98コア" in text
    assert "procdiag check" in text


def test_top_limits_each_list(busy):
    top = _json(busy.close(), "-n", "1")["programs"]
    assert [len(programs) for programs in top.values()] == [1, 1, 1]


def test_a_day_with_many_programs_fits_a_terminal(record):
    times = _every(60, "00:00", "23:59")
    record.host(times, 20.0, io_wait=1.0, disk=(_GB, _GB))
    for i in range(8):
        name = f"a-program-with-a-very-long-name-that-goes-on-{i}"
        record.process(times, name, i + 1, 10.0 * (i + 1), _GB, io=(_GB, _GB))
    text = _run(record.close()).stdout
    assert len(text) < 2600
    assert max(_cols(line) for line in text.splitlines()) <= 100


def test_a_program_name_cannot_act_on_the_terminal(record):
    times = _every(10, "09:00", "09:10")
    record.host(times, 20.0)
    record.process(times, "x\x1b[2J\nfake", 1, 10.0, _MB)
    text = _run(record.close()).stdout
    assert "\x1b" not in text
    assert "x\\x1b[2J\\nfake" in text
