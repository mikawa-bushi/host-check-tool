"""Tests for ``procdiag snapshot`` (procdiag/snapshot.py)."""

from __future__ import annotations

import json
import os
import re
import time
from collections import namedtuple

import pytest
from click.testing import CliRunner
from shellrun import SHELLS
from synth import make_db

import procdiag.snapshot as snap
from procdiag.cli import cli
from procdiag.config import ProcdiagConfig, RulesConfig
from procdiag.core.util import local_minute
from procdiag.kernlog import KernelEvent

_Part = namedtuple("_Part", "device mountpoint fstype opts")
_Usage = namedtuple("_Usage", "total used free percent")


def _statuses(items):
    return {i.name: i.status for i in items}


def _pressure_root(tmp_path, resource: str, avg60: float):
    d = tmp_path / "pressure"
    d.mkdir(exist_ok=True)
    (d / resource).write_text(
        f"some avg10=0.00 avg60={avg60:.2f} avg300=0.00 total=1\n"
        f"full avg10=0.00 avg60={avg60:.2f} avg300=0.00 total=1\n"
    )
    return tmp_path


def _fake_command(tmp_path, monkeypatch, name: str, script: str) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    path = bindir / name
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def _snapshot(tmp_path):
    cfg = ProcdiagConfig(db_path=str(tmp_path / "none.db"))
    return {i.name: i for i in snap.run_snapshot(cfg, sample_sec=0.0)}


class TestChecks:
    def test_disks_capacity_inodes_and_read_only_root(self, monkeypatch, tmp_path):
        data = str(tmp_path)
        parts = [
            _Part("/dev/sda1", "/", "ext4", "ro,relatime"),
            _Part("/dev/sdb1", data, "xfs", "rw"),
            _Part("tmpfs", "/run", "tmpfs", "rw"),  # pseudo-fs: ignored
        ]
        usage = {"/": _Usage(100, 96, 4, 96.0), data: _Usage(100, 50, 50, 50.0)}
        inodes = {"/": (1000, 100), data: (1000, 920)}
        monkeypatch.setattr(snap.psutil, "disk_partitions", lambda all=False: parts)
        monkeypatch.setattr(snap.psutil, "disk_usage", lambda mp: usage[mp])
        import procdiag.samplers.disk as disk_mod

        monkeypatch.setattr(disk_mod, "_inode_usage", lambda mp: inodes[mp])
        st = _statuses(snap._check_disks(ProcdiagConfig()))
        assert st == {
            "disk:/": "ok",  # nothing can be written to it, full or not
            "inode:/": "ok",
            "ro:/": "critical",
            f"disk:{data}": "ok",
            f"inode:{data}": "warning",
        }

    @staticmethod
    def _full_disc(monkeypatch, tmp_path, *others):
        disc = tmp_path / "disc"
        disc.mkdir()
        parts = [_Part("/dev/sr0", str(disc), "udf", "ro,relatime"), *others]
        monkeypatch.setattr(snap.psutil, "disk_partitions", lambda all=False: parts)
        monkeypatch.setattr(
            snap.psutil, "disk_usage", lambda mp: _Usage(100, 100, 0, 100.0)
        )
        import procdiag.samplers.disk as disk_mod

        monkeypatch.setattr(disk_mod, "_inode_usage", lambda mp: (1040, 1040))
        return str(disc), snap._check_disks(ProcdiagConfig())

    def test_a_disc_that_is_full_by_design_is_no_problem(self, monkeypatch, tmp_path):
        disc, items = self._full_disc(monkeypatch, tmp_path)

        assert _statuses(items) == {
            f"disk:{disc}": "ok",
            f"inode:{disc}": "ok",
            f"ro:{disc}": "info",
        }
        assert items[0].detail.startswith("100% 使用")
        assert items[0].hint == ""

    def test_a_full_disk_listed_by_its_read_only_bind_mount_is_critical(
        self, monkeypatch, tmp_path
    ):
        writable = _Part("/dev/sr0", str(tmp_path), "ext4", "rw,relatime")
        disc, items = self._full_disc(monkeypatch, tmp_path, writable)

        assert _statuses(items) == {
            f"disk:{disc}": "critical",
            f"inode:{disc}": "critical",
            f"ro:{disc}": "info",
        }

    def test_a_bind_mounted_file_is_not_a_disk(self, monkeypatch, tmp_path):
        data = tmp_path / "data"
        data.mkdir()
        hosts = tmp_path / "hosts"
        hosts.write_text("127.0.0.1 localhost\n")
        parts = [
            _Part("/dev/mapper/vg-lv", str(data), "ext4", "rw,relatime"),
            _Part("/dev/mapper/vg-lv", str(hosts), "ext4", "ro,relatime"),
        ]
        monkeypatch.setattr(snap.psutil, "disk_partitions", lambda all=False: parts)
        monkeypatch.setattr(
            snap.psutil, "disk_usage", lambda mp: _Usage(100, 50, 50, 50.0)
        )
        import procdiag.samplers.disk as disk_mod

        monkeypatch.setattr(disk_mod, "_inode_usage", lambda mp: (1000, 100))

        st = _statuses(snap._check_disks(ProcdiagConfig()))

        assert st == {f"disk:{data}": "ok", f"inode:{data}": "ok"}

    def test_memory_levels(self, monkeypatch, tmp_path):
        vm = namedtuple("vm", "total available")
        sw = namedtuple("sw", "total used percent")
        monkeypatch.setattr(snap.psutil, "virtual_memory", lambda: vm(100, 3))
        monkeypatch.setattr(snap.psutil, "swap_memory", lambda: sw(100, 85, 85.0))
        items = snap._check_memory(ProcdiagConfig(), tmp_path)
        assert _statuses(items) == {"memory": "critical", "swap": "warning"}
        assert "vmstat 1" in items[1].hint

    def test_cpu_psi_threshold_follows_overrides(self, tmp_path):
        root = _pressure_root(tmp_path, "cpu", 35.0)
        (item,) = snap._check_cpu(ProcdiagConfig(), [50.0, 50.0], root)
        assert item.status == "warning" and "35.0%" in item.detail
        relaxed = ProcdiagConfig(
            rules=RulesConfig(overrides={"CPU-SATURATION-01": {"psi_threshold": 50}})
        )
        (item,) = snap._check_cpu(relaxed, [50.0, 50.0], root)
        assert item.status == "ok"

    def test_fd_usage_and_unlimited_maximum(self, tmp_path):
        fs = tmp_path / "sys" / "fs"
        fs.mkdir(parents=True)
        (fs / "file-nr").write_text("850\t0\t1000\n")
        assert snap._check_fds(tmp_path)[0].status == "warning"
        (fs / "file-nr").write_text(f"850\t0\t{2**63 - 1}\n")
        (item,) = snap._check_fds(tmp_path)
        assert item.status == "ok" and "上限なし" in item.detail

    def test_processes_zombies_and_top_lists(self):
        procs = [
            {"pid": i, "name": f"p{i}", "status": "zombie", "cpu": 0.0, "rss": 0}
            for i in range(60)
        ] + [
            {"pid": 999, "name": "hog", "status": "running", "cpu": 95.0, "rss": 2**30}
        ]
        items = {i.name: i for i in snap._check_processes(procs)}
        assert items["zombies"].status == "warning"
        assert items["top_cpu"].detail.startswith("hog(pid 999) 95%")
        assert items["top_rss"].detail.startswith("hog(pid 999) 1.0GB")

    @staticmethod
    def _kill(ts, pid, name="python", *, cgroup="/app", constraint="NONE"):
        """The three lines the kernel logs for one kill."""
        if cgroup:
            scope = f"constraint=CONSTRAINT_MEMCG,oom_memcg={cgroup}"
            killed = "Memory cgroup out of memory"
        else:
            scope = f"constraint=CONSTRAINT_{constraint},global_oom"
            killed = "Out of memory"
        return [
            KernelEvent(ts, "oom", "sh invoked oom-killer: gfp_mask=0xcc0"),
            KernelEvent(
                ts,
                "oom",
                f"oom-kill:{scope},task_memcg=/app,task={name},pid={pid},uid=1000",
            ),
            KernelEvent(
                ts + 0.1,
                "oom",
                f"{killed}: Killed process {pid} ({name}) total-vm:4kB, anon-rss:4kB",
            ),
        ]

    @staticmethod
    def _kernel_detail(monkeypatch, events):
        monkeypatch.setattr(snap.kernlog, "read_events", lambda since: (events, None))
        (item,) = snap._check_kernel_log()
        return item.detail

    def test_kernel_log_counts_a_kill_once_not_its_three_lines(self, monkeypatch):
        detail = self._kernel_detail(
            monkeypatch, [*self._kill(1.0, 41), *self._kill(9.0, 42)]
        )

        assert detail == (
            f"OOM Killer 2件 (python。最後は {local_minute(9.0)}。"
            "コンテナやサービスのメモリ上限 (cgroup) が原因)"
        )

    def test_kernel_log_names_who_was_killed_and_whose_memory_ran_out(
        self, monkeypatch
    ):
        events = [
            *self._kill(60.0, 40, "node", cgroup=None),
            *self._kill(120.0, 41),
            *self._kill(180.0, 42),
            KernelEvent(200.0, "usb_disconnect", "usb 1-1: USB disconnect"),
            *self._kill(240.0, 43, "ruby", cgroup=None, constraint="CPUSET"),
        ]

        assert self._kernel_detail(monkeypatch, events) == (
            "OOM Killer 4件 (python 2件, node 1件, ruby 1件。"
            f"最後は {local_minute(240.0)} の ruby。"
            "2件はコンテナやサービスのメモリ上限 (cgroup) が原因。"
            "1件はホスト全体のメモリ不足が原因), USB 機器の切断 1件"
        )

    def test_kernel_log_bounds_the_killed_programs(self, monkeypatch):
        events = [
            event
            for i in range(9)
            for event in self._kill(60.0 * i, 40 + i, f"worker-{i}")
        ]

        detail = self._kernel_detail(monkeypatch, events)

        assert "worker-0 1件, worker-1 1件, worker-2 1件, ほか 6件。" in detail
        assert detail.count("worker-") == 4

    def test_kernel_log_does_not_guess_whose_memory_ran_out(self, monkeypatch):
        # Before Linux 4.19 this line is the same for a cgroup and the host.
        line = "Killed process 41 (python) total-vm:4kB, anon-rss:4kB, file-rss:0kB"

        detail = self._kernel_detail(monkeypatch, [KernelEvent(60.0, "oom", line)])

        assert detail == f"OOM Killer 1件 (python。最後は {local_minute(60.0)})"

    def test_a_killed_programs_name_cannot_forge_a_line(self, monkeypatch):
        detail = self._kernel_detail(monkeypatch, self._kill(60.0, 41, "a\x1b[2Jb"))
        item = snap.SnapshotItem("カーネル", "kernel_log", "x", "warning", detail)

        text = snap.render_text([item], hostname="h", color=False, ascii_only=True)

        assert "a\\x1b[2Jb" in text and "\x1b" not in text

    def test_kernel_log_keeps_an_oom_that_names_no_victim(self, monkeypatch):
        line = "Out of memory and no killable processes..."
        events = [KernelEvent(1.0, "oom", line)]
        monkeypatch.setattr(snap.kernlog, "read_events", lambda since: (events, None))

        (item,) = snap._check_kernel_log()

        assert item.detail == "OOM Killer 1件"

    def test_kernel_log_severity_and_unreadable(self, monkeypatch):
        monkeypatch.setattr(
            snap.kernlog,
            "read_events",
            lambda since: ([KernelEvent(1.0, "io_error", "I/O error")] * 2, None),
        )
        (item,) = snap._check_kernel_log()
        assert item.status == "critical" and "2件" in item.detail
        monkeypatch.setattr(snap.kernlog, "read_events", lambda since: (None, None))
        assert snap._check_kernel_log()[0].status == "info"

    def test_services_failed_and_restart_counts(self, monkeypatch):
        monkeypatch.setattr(snap.systemd, "available", lambda: True)
        monkeypatch.setattr(snap.systemd, "failed_units", lambda: ["db.service"])
        monkeypatch.setattr(snap.systemd, "list_service_units", lambda: ["a", "b"])
        monkeypatch.setattr(
            snap.systemd,
            "show_units",
            lambda units: {"a": {"NRestarts": "5"}, "b": {"NRestarts": "0"}},
        )
        st = _statuses(snap._check_services(ProcdiagConfig()))
        assert st == {"failed_units": "warning", "restarted_units": "warning"}
        monkeypatch.setattr(
            snap.systemd, "show_units", lambda units: {"a": {"NRestarts": "1"}}
        )
        assert (
            _statuses(snap._check_services(ProcdiagConfig()))["restarted_units"]
            == "info"
        )

    def test_failing_check_degrades_to_info(self, monkeypatch):
        def boom():
            raise RuntimeError("no timedatectl")

        monkeypatch.setattr(snap.systemd, "ntp_synchronized", boom)
        (item,) = snap._check_time_sync()
        assert item.status == "info" and "no timedatectl" in item.detail


class TestChecksThatCannotRun:
    def test_unreadable_journal_is_not_reported_as_clean(self, tmp_path, monkeypatch):
        # A user outside systemd-journal/adm who has a user journal gets no output, exit 0.
        _fake_command(tmp_path, monkeypatch, "journalctl", "exit 0\n")
        item = _snapshot(tmp_path)["kernel_log"]
        assert item.status == "info"
        assert "読み取れません" in item.detail

    def test_readable_journal_without_anomalies_is_clean(self, tmp_path, monkeypatch):
        _fake_command(
            tmp_path,
            monkeypatch,
            "journalctl",
            'echo "1700000000.000000 host kernel: usb 1-1: new high-speed USB device"\n',
        )
        item = _snapshot(tmp_path)["kernel_log"]
        assert (item.status, item.detail) == ("ok", "異常なし")

    @pytest.mark.parametrize(
        "lines, status",
        [
            (["CPU0: Core temperature above threshold, cpu clock throttled"], "info"),
            (
                [
                    "CPU0: Core temperature above threshold, cpu clock throttled",
                    "app[42]: segfault at 0 ip 0 sp 0 error 4",
                ],
                "warning",
            ),
            (
                [
                    "CPU0: Core temperature above threshold, cpu clock throttled",
                    "blk_update_request: I/O error, dev sda, sector 4096",
                ],
                "critical",
            ),
        ],
    )
    def test_kernel_log_grades_like_kernel_error_rule(
        self, tmp_path, monkeypatch, lines, status
    ):
        script = "".join(f'echo "1700000000.000000 host kernel: {m}"\n' for m in lines)
        _fake_command(tmp_path, monkeypatch, "journalctl", script)
        item = _snapshot(tmp_path)["kernel_log"]
        assert item.status == status
        assert snap.exit_code([item]) == (0 if status == "info" else 1)

    def test_services_unknown_when_systemctl_fails(self, tmp_path, monkeypatch):
        monkeypatch.setattr(snap.systemd, "available", lambda: True)
        _fake_command(
            tmp_path,
            monkeypatch,
            "systemctl",
            'echo "Failed to connect to bus: Connection refused" >&2\nexit 1\n',
        )
        items = _snapshot(tmp_path)
        for name in ("failed_units", "restarted_units"):
            assert items[name].status == "info", name
            assert "確認できません" in items[name].detail, name

    def test_restart_counts_unknown_when_only_show_fails(self, tmp_path, monkeypatch):
        monkeypatch.setattr(snap.systemd, "available", lambda: True)
        _fake_command(
            tmp_path,
            monkeypatch,
            "systemctl",
            'case "$*" in\n'
            "  *--failed*) ;;\n"
            '  list-units*) echo "app.service loaded active running App";;\n'
            "  show*) exit 1;;\n"
            "esac\n",
        )
        items = _snapshot(tmp_path)
        assert (items["failed_units"].status, items["failed_units"].detail) == (
            "ok",
            "なし",
        )
        assert items["restarted_units"].status == "info"
        assert "確認できません" in items["restarted_units"].detail


class TestRecordingStatus:
    """「記録状況」 reads what is recorded, not only the raw samples."""

    @staticmethod
    def _status(tmp_path, *, ages, rollup=False, interval=1.0):
        """The item for system rows that are *ages* seconds old."""
        now = time.time()
        store = make_db(tmp_path)
        store.set_meta(
            "config",
            ProcdiagConfig(sampling={"system_interval": interval}).to_json(),
        )
        store.conn.commit()
        for age in ages:
            if rollup:
                store.conn.execute(
                    "INSERT INTO sys_rollup_1m (ts_min) VALUES (?)", (now - age,)
                )
            else:
                store.conn.execute(
                    "INSERT INTO sys_samples (ts) VALUES (?)", (now - age,)
                )
        store.conn.commit()
        store.close()
        cfg = ProcdiagConfig(db_path=str(store.path))
        (item,) = snap._check_recording(cfg)
        return item

    def test_a_db_with_only_rollups_is_a_stopped_recording(self, tmp_path):
        day = 86400.0
        item = self._status(tmp_path, ages=[9 * day, 5 * day], rollup=True)
        assert item.status == "info"
        assert "記録は停止中 (最終記録 5日" in item.detail

    @pytest.mark.parametrize(
        "interval, age, running",
        [(1.0, 120, True), (1.0, 400, False), (360.0, 400, True), (360.0, 1500, False)],
    )
    def test_running_is_told_by_the_interval_of_the_recording(
        self, tmp_path, interval, age, running
    ):
        item = self._status(tmp_path, ages=[7200, age], interval=interval)
        assert item.detail.startswith("記録中" if running else "記録は停止中")


class TestRunAndCli:
    def test_real_host_snapshot(self, tmp_path):
        cfg = ProcdiagConfig(db_path=str(tmp_path / "none.db"))
        items = snap.run_snapshot(cfg, sample_sec=0.1)
        names = {i.name for i in items}
        assert {"cpu", "memory", "zombies", "recording"} <= names
        assert all(i.status in ("ok", "warning", "critical", "info") for i in items)
        assert snap.exit_code(items) in (0, 1)

    @pytest.mark.parametrize("args", [["--format", "json"], ["--ascii", "--no-color"]])
    def test_cli(self, tmp_path, monkeypatch, args):
        monkeypatch.chdir(tmp_path)  # no ./config.py → defaults
        monkeypatch.setattr(
            snap,
            "run_snapshot",
            lambda cfg: [
                snap.SnapshotItem("CPU", "cpu", "CPU", "warning", "高い", "確認")
            ],
        )
        result = CliRunner().invoke(cli, ["snapshot", *args])
        assert result.exit_code == 1
        if "--format" in args:
            data = json.loads(result.output)
            assert data["summary"]["warning"] == 1
        else:
            assert "[WARN] CPU: 高い" in result.output and "→ 確認" in result.output


class TestHintsQuoteTheMountPoint:
    @pytest.mark.parametrize("shell", SHELLS)
    @pytest.mark.parametrize(
        "label", ["x'; touch $MARK; #`", "usb`disk", "a'b", "$(reboot)`"], ids=repr
    )
    def test_a_hostile_label_is_one_argument_when_pasted(
        self, monkeypatch, tmp_path, stubs, shell, label
    ):
        mount = tmp_path / label
        mount.mkdir()
        parts = [_Part("/dev/sdb1", str(mount), "ext4", "rw")]
        monkeypatch.setattr(snap.psutil, "disk_partitions", lambda all=False: parts)
        monkeypatch.setattr(
            snap.psutil, "disk_usage", lambda mp: _Usage(100, 97, 3, 97.0)
        )
        import procdiag.samplers.disk as disk_mod

        monkeypatch.setattr(disk_mod, "_inode_usage", lambda mp: (1000, 990))

        items = {i.name: i for i in snap._check_disks(ProcdiagConfig())}

        (du,) = [
            c
            for c in re.findall(r"`([^`]*)`", items[f"disk:{mount}"].hint)
            if c.startswith("du ")
        ]
        assert stubs.paste(shell, du).calls == [("du", ["-sh", f"{mount}/*"])]
        (inodes,) = [
            c
            for c in re.findall(r"`([^`]*)`", items[f"inode:{mount}"].hint)
            if "du --inodes" in c
        ]
        assert stubs.paste(shell, inodes).calls == [
            ("sudo", ["du", "--inodes", "-x", str(mount)])
        ]

    def test_a_mount_point_with_a_space_is_one_argument_of_each_command(
        self, monkeypatch, tmp_path
    ):
        import shlex

        mount = tmp_path / "USB DISK"
        mount.mkdir()
        parts = [_Part("/dev/sdb1", str(mount), "ext4", "rw")]
        monkeypatch.setattr(snap.psutil, "disk_partitions", lambda all=False: parts)
        monkeypatch.setattr(
            snap.psutil, "disk_usage", lambda mp: _Usage(100, 97, 3, 97.0)
        )
        import procdiag.samplers.disk as disk_mod

        monkeypatch.setattr(disk_mod, "_inode_usage", lambda mp: (1000, 990))

        items = {i.name: i for i in snap._check_disks(ProcdiagConfig())}

        usage = re.findall(r"`([^`]*)`", items[f"disk:{mount}"].hint)
        (du,) = [c for c in usage if c.startswith("du ")]
        assert shlex.split(du.split("|")[0])[-1] == f"{mount}/*"
        inodes = re.findall(r"`([^`]*)`", items[f"inode:{mount}"].hint)
        (du,) = [c for c in inodes if "du --inodes" in c]
        assert shlex.split(du.split("|")[0])[-1] == str(mount)


class TestOneFilesystemUnderSeveralMountPoints:
    def test_a_bind_mount_is_listed_once_but_keeps_its_own_read_only_flag(
        self, monkeypatch, tmp_path
    ):
        data = tmp_path / "data"
        view = tmp_path / "view"
        data.mkdir()
        view.mkdir()
        parts = [
            _Part("/dev/sdb1", str(data), "ext4", "rw,relatime"),
            _Part("/dev/sdb1", str(view), "ext4", "ro,relatime"),
        ]
        monkeypatch.setattr(snap.psutil, "disk_partitions", lambda all=False: parts)
        monkeypatch.setattr(
            snap.psutil, "disk_usage", lambda mp: _Usage(100, 96, 4, 96.0)
        )
        import procdiag.samplers.disk as disk_mod

        monkeypatch.setattr(disk_mod, "_inode_usage", lambda mp: (1000, 960))

        st = _statuses(snap._check_disks(ProcdiagConfig()))

        assert st == {
            f"disk:{data}": "critical",
            f"inode:{data}": "critical",
            f"ro:{view}": "info",
        }

    def test_two_devices_of_the_same_size_are_two_disks(self, monkeypatch, tmp_path):
        a, b = tmp_path / "a", tmp_path / "b"
        a.mkdir()
        b.mkdir()
        parts = [
            _Part("/dev/sdb1", str(a), "ext4", "rw"),
            _Part("/dev/sdc1", str(b), "ext4", "rw"),
        ]
        monkeypatch.setattr(snap.psutil, "disk_partitions", lambda all=False: parts)
        monkeypatch.setattr(
            snap.psutil, "disk_usage", lambda mp: _Usage(100, 50, 50, 50.0)
        )
        import procdiag.samplers.disk as disk_mod

        monkeypatch.setattr(disk_mod, "_inode_usage", lambda mp: (1000, 100))

        st = _statuses(snap._check_disks(ProcdiagConfig()))

        assert set(st) == {f"disk:{a}", f"inode:{a}", f"disk:{b}", f"inode:{b}"}
