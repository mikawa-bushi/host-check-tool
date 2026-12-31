"""OOM-KILL-01 on what a recording proves.

A kernel line that names its victim is one finding, whatever the process samples
hold.  Without one, a program is suspected only when it vanished while the
recording went on, in a memory crisis that is more than a stray swapped page.
"""

from __future__ import annotations

import time
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from synth import make_db
from test_process_identity import _host, _oom_line, _register, _sample

from procdiag.cli import cli
from procdiag.config import ProcdiagConfig, RulesConfig
from procdiag.core import Confidence
from procdiag.core.result import Window
from procdiag.diagnosis import Engine
from procdiag.kernlog import parse_short_unix

_MiB = 1024**2
_GiB = 1024**3
_PAGE = 4096


class _Recording:
    """*hours* of an 8 GiB host at 10 s, with sshd (PID 50) in every scan.

    Times are seconds from the start.  ``stopped`` is a ``(from, to)`` in which
    nothing was recorded.
    """

    def __init__(self, tmp_path, hours=2, *, stopped=(0, 0), crisis=(0, 0), swap=None):
        self.store = make_db(tmp_path, hours=hours)
        self.end = hours * 3600
        self.t0 = time.time() // 60 * 60 - self.end - 60
        self.stopped = stopped
        self.store.buffer(
            "sys_samples",
            [
                _host(
                    self.t0 + i,
                    crisis=crisis[0] < i <= crisis[1],
                    swap_out=(swap or {}).get(i, 0),
                )
                for i in self._recorded(0, self.end)
            ],
        )
        self.run("sshd", 50, 0, self.end, rss=20 * _MiB)

    def _recorded(self, start, end, step=10):
        off, on = self.stopped
        return [i for i in range(start, end + 1, step) if not off < i < on]

    def run(self, name, pid, start, end, *, rss=4 * _GiB, step=10, args=""):
        proc_id = _register(self.store, name, f"/opt/{name}{args}", self.t0)
        self.store.buffer(
            "proc_samples",
            [
                _sample(self.t0 + i, proc_id, pid, rss=rss)
                for i in self._recorded(start, end, step)
            ],
        )

    def kernel(self, at, *lines):
        self.store.buffer("kernel_events", [(self.t0 + at, "oom", x) for x in lines])

    def oom_counts(self, count, *, step=10):
        """The kernel's count of kills at each scan: *count* of its second."""
        self.store.buffer(
            "proc_counts",
            [
                (self.t0 + i, 100, 0, count(i))
                for i in self._recorded(0, self.end, step)
            ],
        )

    def session(self, start, end):
        self.store.conn.execute(
            "INSERT INTO sessions (started_ts, boot_time, hostname, "
            "procdiag_version, last_alive_ts, stopped_ts) VALUES (?, ?, 'h', 'x', ?, ?)",
            (self.t0 + start, self.t0 + start - 60, self.t0 + end, self.t0 + end),
        )

    def diagnose(self, *, journal=(), overrides=None, window=None):
        self.store.flush(reason="synth")
        config = ProcdiagConfig(
            rules=RulesConfig(overrides={"OOM-KILL-01": overrides or {}})
        )
        with patch(
            "procdiag.diagnosis.crash._read_oom_journal", return_value=list(journal)
        ):
            diag = Engine(config).run(self.store, only=["OOM-KILL-01"], window=window)
        assert diag.evaluated_rules == ["OOM-KILL-01"]
        return diag.findings


def _cgroup_lines(pid, name, cgroup):
    return (
        "oom-kill:constraint=CONSTRAINT_MEMCG,nodemask=(null),cpuset=user.slice,"
        f"mems_allowed=0,oom_memcg={cgroup},task_memcg={cgroup},"
        f"task={name},pid={pid},uid=1000",
        f"Memory cgroup out of memory: Killed process {pid} ({name}) "
        "total-vm:9000000kB, anon-rss:1048576kB, file-rss:0kB, shmem-rss:0kB, "
        "UID:1000 pgtables:13440kB oom_score_adj:200",
    )


class TestEveryRecordedKillIsOneFinding:
    def test_check_reports_a_victim_no_scan_saw(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.kernel(3605, _oom_line(4242, "ffmpeg"))
        rec.store.flush(reason="synth")
        path = str(rec.store.path)
        rec.store.close()

        result = CliRunner().invoke(cli, ["check", "--db", path])

        assert result.exit_code == 1, result.output
        assert "ffmpeg (PID 4242) がカーネルに強制終了されました" in result.output
        assert "Killed process 4242 (ffmpeg)" in result.output
        assert "直前のプロセスの記録にこの PID はありません" in result.output

    def test_an_unsampled_victim_has_the_size_the_kernel_logged(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.kernel(3605, _oom_line(4242, "ffmpeg"))

        (f,) = rec.diagnose()

        assert f.confidence is Confidence.HIGH
        assert f.subject == "ffmpeg"
        assert f.evidence["last_rss_mb"] == round(3_100_000 / 1024, 1)
        assert f.evidence["last_seen"] is None

    def test_a_kill_after_the_recorder_stalled(self, tmp_path):
        rec = _Recording(tmp_path, stopped=(3510, 3610))
        rec.run("app", 4242, 0, 3510)
        rec.run("app", 5000, 3610, rec.end, rss=100 * _MiB)
        rec.kernel(3600, _oom_line(4242, "app"))

        (f,) = rec.diagnose()

        assert f.evidence["pid"] == 4242
        assert f.evidence["last_seen"] == rec.t0 + 3510
        assert "最終 RSS 4096.0 MB, 生存 58.5分" in f.summary

    def test_a_kill_just_before_the_recording_ends(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.run("app", 4242, 0, rec.end - 40)
        rec.kernel(rec.end - 40, _oom_line(4242, "app"))

        (f,) = rec.diagnose()

        assert f.evidence["pid"] == 4242

    def test_a_kill_read_by_the_stop_after_the_last_sample(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.run("app", 4242, 0, rec.end)
        rec.kernel(rec.end + 5, _oom_line(4242, "app"))

        (f,) = rec.diagnose()

        assert f.evidence["last_rss_mb"] == 4096.0

    @pytest.mark.parametrize("reaped_at", [5400, 7200], ids=["later", "never"])
    def test_a_victim_left_as_a_zombie(self, tmp_path, reaped_at):
        """Its size is that before the kill, and it is not suspected again."""
        rec = _Recording(tmp_path, crisis=(5300, 5400))
        rec.run("app", 4242, 0, 3600)
        rec.run("app", 4242, 3610, reaped_at, rss=0)
        rec.kernel(3605, _oom_line(4242, "app"))

        (f,) = rec.diagnose()

        assert "最終 RSS 4096.0 MB, 生存 60.0分" in f.summary

    def test_a_kill_between_scans_five_minutes_apart(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.store.flush()
        rec.store.conn.execute("DELETE FROM proc_samples")
        rec.run("sshd", 50, 0, rec.end, step=300)
        rec.run("app", 4242, 0, 3600, step=300)
        rec.run("app", 5000, 3900, rec.end, step=300)
        rec.kernel(3850, _oom_line(4242, "app"))

        (f,) = rec.diagnose()

        assert f.evidence["last_seen"] == rec.t0 + 3600

    def test_a_kill_while_the_recorder_was_stopped_is_named_by_its_line(self, tmp_path):
        """The PID may be another program's after a reboot."""
        rec = _Recording(tmp_path, hours=6, stopped=(3600, 14400))
        rec.run("cron", 4242, 0, 3600)
        rec.kernel(9000, _oom_line(4242, "app"))

        (f,) = rec.diagnose()

        assert f.subject == "app"
        assert f.evidence["last_seen"] is None

    def test_a_kill_after_a_period_belongs_to_the_next_one(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.kernel(3700, _oom_line(4242, "app"))

        found = [
            rec.diagnose(window=Window(rec.t0 + a, rec.t0 + b))
            for a, b in ((0, 3600), (3600, 7200))
        ]

        assert [len(findings) for findings in found] == [0, 1]

    def test_the_two_lines_of_a_kill_are_one_finding(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.kernel(3600, *_cgroup_lines(4242, "java", "/system.slice/app.service"))

        assert len(rec.diagnose()) == 1

    def test_a_pid_killed_again_much_later_is_another_kill(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.kernel(1800, _oom_line(4242, "app"))
        rec.kernel(5400, _oom_line(4242, "app"))

        assert len(rec.diagnose()) == 2

    def test_the_process_that_asked_for_memory_is_not_the_victim(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.kernel(3600, "java invoked oom-killer: gfp_mask=0x140cca, order=0")

        assert rec.diagnose() == []

    def test_a_crash_loop_does_not_hide_another_victim(self, tmp_path):
        rec = _Recording(tmp_path)
        for i in range(8):
            rec.kernel(600 * (i + 1), _oom_line(6000 + i, "worker"))
        rec.kernel(
            3000, "Out of memory: Killed process 77 (db) total-vm:9kB, anon-rss:2048kB"
        )

        found = rec.diagnose()

        assert len(found) == 5
        assert [f.subject for f in found][:2] == ["worker", "db"]
        assert "ほかに 4 件の強制終了を記録" in found[0].summary
        assert "ほかに 4 件あります" in found[0].proposal
        assert not any("ほかに" in f.summary for f in found[1:])

    def test_the_kills_come_before_a_larger_suspicion(self, tmp_path):
        rec = _Recording(tmp_path, crisis=(3540, 3600))
        rec.run("big", 4000, 0, 3600, rss=5 * _GiB)
        rec.kernel(3600, _oom_line(4242, "small"))

        assert [f.subject for f in rec.diagnose()] == ["small", "big"]
        (only,) = rec.diagnose(overrides={"max_findings": 1})
        assert only.subject == "small"


class TestCgroupKill:
    def test_it_names_the_cgroup_and_does_not_blame_the_host(self, tmp_path):
        rec = _Recording(tmp_path, crisis=(3540, 3600))
        rec.run("java", 4242, 0, 3600, rss=_GiB)
        rec.kernel(3600, *_cgroup_lines(4242, "java", "/system.slice/app.service"))

        (f,) = rec.diagnose()

        assert "app.service のメモリ上限 (cgroup) のため" in f.summary
        assert "/system.slice/app.service" in f.proposal
        assert "ホスト全体のメモリが尽きたのではありません" in f.proposal
        assert "メモリ増設" not in f.proposal
        assert "psi_mem_full10" not in f.proposal

    def test_a_line_without_the_path_still_says_it_was_a_limit(self, tmp_path):
        rec = _Recording(tmp_path)
        rec.kernel(3600, _cgroup_lines(4242, "java", "/x")[1])

        (f,) = rec.diagnose()

        assert "コンテナやサービス のメモリ上限 (cgroup) のため" in f.summary

    def test_the_recorded_line_keeps_the_victim_after_long_paths(self):
        cgroup = "/kubepods.slice/kubepods-burstable.slice/cri-" + "f" * 120 + ".scope"
        line = _cgroup_lines(4242, "java", cgroup)[0]

        (event,), _ = parse_short_unix(f"1700000000.5 host kernel: {line}\n")

        assert event.message.endswith("task=java,pid=4242,uid=1000")


class TestVanishedOnlyWhileTheRecordingWentOn:
    @pytest.mark.parametrize("resumed", [14400, 3780], ids=["hours", "3 minutes"])
    def test_programs_not_opened_again_after_a_restart(self, tmp_path, resumed):
        rec = _Recording(
            tmp_path, hours=6, stopped=(3600, resumed), swap={3540: 50 * _MiB}
        )
        rec.session(0, 3600)
        rec.session(resumed - 1, rec.end)
        for pid, name in enumerate(("chrome", "code"), 4000):
            rec.run(name, pid, 0, 3600)

        assert rec.diagnose() == []

    def test_programs_closed_by_the_shutdown_just_before_the_recorder(self, tmp_path):
        rec = _Recording(
            tmp_path, hours=6, stopped=(3600, 14400), swap={3540: 50 * _MiB}
        )
        rec.run("chrome", 4000, 0, 3580)

        assert rec.diagnose() == []

    def test_programs_running_at_the_end_with_scans_five_minutes_apart(self, tmp_path):
        rec = _Recording(tmp_path, swap={7000: 50 * _MiB})
        rec.run("postgres", 4000, 40, rec.end, step=300)
        rec.store.flush()
        rec.store.conn.execute(
            "DELETE FROM proc_samples WHERE ts NOT IN "
            "(SELECT ts FROM proc_samples WHERE pid = 4000)"
        )

        assert rec.diagnose() == []

    def test_a_program_gone_before_the_recording_stopped_is_still_suspected(
        self, tmp_path
    ):
        rec = _Recording(tmp_path, hours=6, stopped=(5400, 14400), crisis=(3540, 3600))
        rec.run("app", 4242, 0, 3600)

        (f,) = rec.diagnose()

        assert f.evidence["pid"] == 4242
        assert f.confidence is Confidence.MEDIUM


class TestSwapOutThatIsACrisis:
    @pytest.mark.parametrize(
        ("swap", "suspected"),
        [
            ({3550: _PAGE}, False),
            ({3550: _MiB - 1}, False),
            ({3550: _MiB}, True),
            ({3500: _MiB // 2, 3550: _MiB // 2}, True),
            ({3000: _MiB // 2, 3550: _MiB // 2}, False),
        ],
        ids=["a page", "under 1 MiB", "1 MiB", "1 MiB in two samples", "far apart"],
    )
    def test_it_adds_up_to_a_mebibyte_around_the_disappearance(
        self, tmp_path, swap, suspected
    ):
        rec = _Recording(tmp_path, swap=swap)
        rec.run("gimp", 4000, 0, 3600)

        found = rec.diagnose()

        assert [f.subject for f in found] == ["gimp"] * suspected


class TestJournalNamesOnePid:
    def test_another_process_of_the_same_name_is_not_confirmed(self, tmp_path):
        rec = _Recording(tmp_path, crisis=(3540, 3600))
        rec.run("python3", 4242, 0, 3600, args=" /opt/big.py")
        rec.run("python3", 5151, 0, 3600, args=" /opt/client.py")

        found = rec.diagnose(journal=[_oom_line(4242, "python3")])

        assert {f.evidence["pid"]: f.confidence for f in found} == {
            4242: Confidence.HIGH,
            5151: Confidence.MEDIUM,
        }


class TestTheKernelsOwnCount:
    """``proc_counts.oom_kills`` tells a program that ended from one killed."""

    @staticmethod
    def _vanished(tmp_path, **options):
        """A 4 GiB program gone after its scan at 3600 s, in a crisis."""
        rec = _Recording(tmp_path, crisis=(3500, 3650), **options)
        rec.run("batch", 700, 0, 3600)
        return rec

    def test_a_program_that_ended_while_nothing_was_killed_is_no_finding(
        self, tmp_path
    ):
        rec = self._vanished(tmp_path)
        rec.oom_counts(lambda i: 68)

        assert rec.diagnose() == []

    @pytest.mark.parametrize(
        "counted_from",
        [3610, 3620, 3600, 3560],
        ids=[
            "before the scan that missed it",
            "during the scan that missed it",
            "during the last scan that saw it",
            "still dying when last seen",
        ],
    )
    def test_a_program_that_vanished_as_the_count_rose_is_suspected(
        self, tmp_path, counted_from
    ):
        rec = self._vanished(tmp_path)
        rec.oom_counts(lambda i: 68 + (i >= counted_from))

        (f,) = rec.diagnose()

        assert f.subject == "batch"
        assert "oom_daemon" not in f.evidence

    @pytest.mark.parametrize("known", [None, "column missing"])
    def test_without_a_count_the_suspicion_stays(self, tmp_path, known):
        rec = self._vanished(tmp_path)
        if known is None:
            rec.oom_counts(lambda i: None)
        else:
            rec.store.conn.execute("ALTER TABLE proc_counts DROP COLUMN oom_kills")

        (f,) = rec.diagnose()

        assert f.subject == "batch"

    def test_a_zombie_was_killed_when_it_was_last_alive(self, tmp_path):
        rec = _Recording(tmp_path, crisis=(3500, 3900))
        rec.run("batch", 700, 0, 3300)
        rec.run("batch", 700, 3310, 3600, rss=0)  # killed, not reaped until then
        rec.oom_counts(lambda i: 68 + (i >= 3310))

        (f,) = rec.diagnose()

        assert f.subject == "batch"

    def test_the_count_of_another_boot_says_nothing(self, tmp_path):
        rec = _Recording(tmp_path, crisis=(3500, 3650), stopped=(3300, 3570))
        rec.run("batch", 700, 0, 3600)
        rec.session(0, 3300)
        rec.session(3570, rec.end)
        rec.oom_counts(lambda i: 1)  # 1 before the reboot, and 1 since

        (f,) = rec.diagnose()

        assert f.subject == "batch"

    def test_a_userspace_oom_daemon_is_named(self, tmp_path):
        rec = self._vanished(tmp_path)
        rec.run("systemd-oomd", 60, 0, rec.end, rss=5 * _MiB)
        rec.oom_counts(lambda i: 68)

        (f,) = rec.diagnose()

        assert f.evidence["oom_daemon"] == "systemd-oomd"
        assert "動いていた systemd-oomd が終了させたか" in f.proposal
        assert "OOM Killer によるプロセス強制終了を検出" not in f.proposal
