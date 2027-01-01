"""Tests for procdiag.doctor and the ``procdiag doctor`` CLI command.

Fixture layout
--------------
Re-uses existing fixtures:
  tests/fixtures/proc_tree/        — PSI available (pressure/cpu exists)
  tests/fixtures/proc_tree_nopsi/  — PSI absent (no pressure/ directory)
  tests/fixtures/cgroup_tree/      — cgroup v2 (cgroup.controllers exists)
  tests/fixtures/cgroup_tree_v1/   — cgroup v1 (no cgroup.controllers)

New doctor-specific fixtures are created in:
  tests/fixtures/doctor_proc/      — minimal proc tree for smaps tests
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import psutil
import pytest
from click.testing import CliRunner

from procdiag.bundle import create_bundle
from procdiag.cli import cli
from procdiag.config import ProcdiagConfig
from procdiag.doctor import (
    DoctorCheck,
    _check_cgroup_v2,
    _check_config_security,
    _check_db_disk,
    _check_disk_uuid,
    _check_io_counters,
    _check_journal,
    _check_psi,
    _check_root,
    _check_sensors,
    _check_smaps,
    run_doctor,
)
from procdiag.storage import Storage

# ---------------------------------------------------------------------------
# Paths to fixture trees
# ---------------------------------------------------------------------------

FIXTURES_DIR = Path(__file__).parent / "fixtures"
PROC_TREE = FIXTURES_DIR / "proc_tree"
PROC_TREE_NOPSI = FIXTURES_DIR / "proc_tree_nopsi"
CGROUP_TREE = FIXTURES_DIR / "cgroup_tree"
CGROUP_TREE_V1 = FIXTURES_DIR / "cgroup_tree_v1"


@pytest.fixture(scope="session")
def doctor_proc(tmp_path_factory):
    """Minimal /proc tree with smaps_rollup for the current pid.

    Built in the session tmp dir — tests must never write into the
    repo's fixtures/ (the pid-named dirs would pile up run after run).
    """
    root = tmp_path_factory.mktemp("doctor_proc")
    pid_dir = root / str(os.getpid())
    pid_dir.mkdir(parents=True)
    (pid_dir / "smaps_rollup").write_text(
        "Rss:               1024 kB\nPss:               512 kB\n"
    )
    return root


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def runner():
    """CliRunner instance."""
    return CliRunner()


@pytest.fixture()
def default_config():
    """ProcdiagConfig with all defaults."""
    return ProcdiagConfig()


def _fake_command(tmp_path, monkeypatch, name: str, script: str) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir(exist_ok=True)
    path = bindir / name
    path.write_text("#!/bin/sh\n" + script)
    path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}{os.environ['PATH']}")


def _process(*, io_ok: bool) -> MagicMock:
    """A psutil.Process whose I/O counters can be read or not."""
    p = MagicMock(spec=psutil.Process)
    if io_ok:
        p.io_counters.return_value = MagicMock(read_bytes=100, write_bytes=200)
    else:
        p.io_counters.side_effect = psutil.AccessDenied(0)
    return p


def _doctor(tmp_path, monkeypatch, *args: str) -> dict:
    monkeypatch.chdir(tmp_path)
    result = CliRunner().invoke(cli, ["doctor", "--format", "json", *args])
    assert result.exit_code in (0, 2), result.output
    return {c["name"]: c for c in json.loads(result.output)}


skip_if_root = pytest.mark.skipif(
    os.geteuid() == 0, reason="root ignores file permissions"
)


# ===========================================================================
# _check_psi
# ===========================================================================


class TestCheckPsi:
    def test_psi_available(self):
        result = _check_psi(PROC_TREE)
        assert result.name == "psi"
        assert result.status == "ok"

    def test_psi_not_available(self):
        result = _check_psi(PROC_TREE_NOPSI)
        assert result.name == "psi"
        assert result.status == "degraded"
        assert "PSI 非対応" in result.detail

    def test_psi_unexpected_exception_returns_degraded(self, tmp_path):
        # A path where pressure/cpu is a directory (unreadable as text).
        p = tmp_path / "pressure" / "cpu"
        p.mkdir(parents=True)
        result = _check_psi(tmp_path)
        # Attempting to read a directory as text → OSError → degraded.
        assert result.status == "degraded"


# ===========================================================================
# _check_cgroup_v2
# ===========================================================================


class TestCheckCgroupV2:
    def test_cgroup_v2_present(self):
        result = _check_cgroup_v2(CGROUP_TREE)
        assert result.name == "cgroup_v2"
        assert result.status == "ok"

    def test_cgroup_v1_no_controllers(self):
        result = _check_cgroup_v2(CGROUP_TREE_V1)
        assert result.name == "cgroup_v2"
        assert result.status == "degraded"
        assert "cgroup v2 なし" in result.detail

    def test_no_unit_in_sight_is_degraded(self, tmp_path):
        """A container sees a cgroup v2 tree of its own, without system.slice."""
        (tmp_path / "cgroup.controllers").write_text("cpu io memory pids\n")
        result = _check_cgroup_v2(tmp_path)
        assert result.status == "degraded"
        assert "コンテナ" in result.detail

    def test_nonexistent_cgroup_root_is_degraded(self, tmp_path):
        result = _check_cgroup_v2(tmp_path / "nonexistent")
        assert result.status == "degraded"


# ===========================================================================
# _check_root
# ===========================================================================


class TestCheckRoot:
    def _detail(self, monkeypatch, *, uid: int, denied: int) -> str:
        monkeypatch.setattr(os, "geteuid", lambda: uid)
        procs = [_process(io_ok=i >= denied) for i in range(10)]
        with patch("procdiag.doctor.psutil.process_iter", return_value=iter(procs)):
            result = _check_root()
        assert result.name == "root"
        assert result.status == "info"
        return result.detail

    def test_a_user_is_told_what_root_would_read(self, monkeypatch):
        assert "非 root" in self._detail(monkeypatch, uid=1000, denied=8)

    def test_root_reads_every_process(self, monkeypatch):
        assert "全プロセス" in self._detail(monkeypatch, uid=0, denied=0)

    def test_root_without_the_capability_does_not(self, monkeypatch):
        """Root in a container lacks CAP_SYS_PTRACE unless it was given."""
        detail = self._detail(monkeypatch, uid=0, denied=8)
        assert "全プロセス" not in detail
        assert "CAP_SYS_PTRACE" in detail

    def test_geteuid_exception_still_returns_info(self, monkeypatch):
        def raise_oserror():
            raise OSError("err")

        monkeypatch.setattr(os, "geteuid", raise_oserror)
        result = _check_root()
        assert result.status == "info"


# ===========================================================================
# _check_io_counters (mocked)
# ===========================================================================


class TestCheckIoCounters:
    def test_all_ok_returns_ok(self):
        procs = [_process(io_ok=True) for _ in range(10)]
        with patch("procdiag.doctor.psutil.process_iter", return_value=iter(procs)):
            result = _check_io_counters()
        assert result.name == "io_counters"
        assert result.status == "ok"
        assert "100%" in result.detail

    def test_half_fail_returns_degraded(self):
        procs = [_process(io_ok=(i % 2 == 0)) for i in range(10)]
        with patch("procdiag.doctor.psutil.process_iter", return_value=iter(procs)):
            result = _check_io_counters()
        assert result.status == "degraded"
        assert "欠損率" in result.detail

    def test_no_such_process_is_neutral(self):
        """Processes that vanish between list and access are not counted as failures."""
        p_ok = _process(io_ok=True)
        p_gone = MagicMock(spec=psutil.Process)
        p_gone.io_counters.side_effect = psutil.NoSuchProcess(0)
        with patch(
            "procdiag.doctor.psutil.process_iter",
            return_value=iter([p_ok, p_gone]),
        ):
            result = _check_io_counters()
        assert result.status == "ok"
        assert "1/1" in result.detail

    def test_miss_rate_counts_every_process(self, tmp_path, monkeypatch):
        procs = [_process(io_ok=False) for _ in range(80)]
        procs += [_process(io_ok=True) for _ in range(20)]
        with patch("procdiag.doctor.psutil.process_iter", return_value=iter(procs)):
            check = _doctor(tmp_path, monkeypatch)["io_counters"]
        assert check["status"] == "degraded"
        assert "約 80%" in check["detail"]

    def test_process_iter_exception_returns_degraded(self):
        with patch(
            "procdiag.doctor.psutil.process_iter",
            side_effect=RuntimeError("boom"),
        ):
            result = _check_io_counters()
        assert result.status == "degraded"
        assert "予期しない例外" in result.detail


# ===========================================================================
# _check_smaps
# ===========================================================================


class TestCheckSmaps:
    def test_smaps_readable(self, doctor_proc):
        result = _check_smaps(doctor_proc)
        assert result.name == "smaps"
        assert result.status == "ok"

    def test_smaps_not_readable(self, tmp_path):
        # tmp_path has no <pid>/smaps_rollup → OSError → degraded.
        result = _check_smaps(tmp_path)
        assert result.status == "degraded"
        assert "PSS 精査不可" in result.detail

    def test_smaps_exception_returns_degraded(self, monkeypatch):
        def raise_oserror():
            raise OSError("err")

        monkeypatch.setattr(os, "getpid", raise_oserror)
        result = _check_smaps(Path("/proc"))
        assert result.status == "degraded"


# ===========================================================================
# _check_journal
# ===========================================================================


class TestCheckJournal:
    def test_degraded_when_kernel_log_is_unreadable(self, tmp_path, monkeypatch):
        # A user outside systemd-journal/adm who has a user journal gets no output, exit 0.
        _fake_command(tmp_path, monkeypatch, "journalctl", "exit 0\n")
        check = _doctor(tmp_path, monkeypatch)["journal"]
        assert check["status"] == "degraded"
        assert "KERNEL-ERROR-01" in check["detail"]
        assert "DISK-JOURNAL-01" not in check["detail"]

    def test_root_is_not_told_to_become_root(self, monkeypatch):
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        with patch("procdiag.doctor.kernlog.journal_readable", return_value=False):
            result = _check_journal()
        assert result.status == "degraded"
        assert "root または" not in result.detail
        assert "ジャーナル" in result.detail

    def test_ok_when_kernel_log_is_readable(self, tmp_path, monkeypatch):
        _fake_command(
            tmp_path,
            monkeypatch,
            "journalctl",
            'echo "Nov 13 09:00:00 host kernel: Linux version 6.8.0"\n',
        )
        check = _doctor(tmp_path, monkeypatch)["journal"]
        assert check["status"] == "ok"
        assert "KERNEL-ERROR-01" in check["detail"]
        assert "DISK-JOURNAL-01" not in check["detail"]

    def test_journal_exception_returns_degraded(self):
        with patch(
            "procdiag.doctor.kernlog.journal_readable",
            side_effect=RuntimeError("boom"),
        ):
            result = _check_journal()
        assert result.status == "degraded"
        assert "予期しない例外" in result.detail


# ===========================================================================
# _check_sensors
# ===========================================================================


class TestCheckSensors:
    def test_sensors_available(self):
        with patch(
            "procdiag.doctor.psutil.sensors_temperatures",
            return_value={"coretemp": [MagicMock()]},
        ):
            result = _check_sensors()
        assert result.name == "sensors"
        assert result.status == "ok"

    def test_no_sensors_returns_info(self):
        with patch(
            "procdiag.doctor.psutil.sensors_temperatures",
            return_value={},
        ):
            result = _check_sensors()
        assert result.status == "info"
        assert "温度センサなし" in result.detail

    @pytest.mark.parametrize("chip", ["nvme", "drivetemp", "iwlwifi_1", "amdgpu"])
    def test_a_host_with_only_non_cpu_sensors_has_no_cpu_temperature(self, chip):
        reading = SimpleNamespace(label="Composite", current=41.0, high=80.0)
        with patch(
            "procdiag.doctor.psutil.sensors_temperatures",
            return_value={chip: [reading]},
        ):
            result = _check_sensors()
        assert result.status == "info"
        assert "温度センサなし" in result.detail

    def test_a_cpu_sensor_is_a_temperature_sensor(self):
        reading = SimpleNamespace(label="Package id 0", current=52.0, high=100.0)
        with patch(
            "procdiag.doctor.psutil.sensors_temperatures",
            return_value={"nvme": [reading], "coretemp": [reading]},
        ):
            result = _check_sensors()
        assert result.status == "ok"

    def test_exception_returns_info(self):
        with patch(
            "procdiag.doctor.psutil.sensors_temperatures",
            side_effect=AttributeError("not supported"),
        ):
            result = _check_sensors()
        assert result.status == "info"


# ===========================================================================
# _check_db_disk
# ===========================================================================


class TestCheckDbDisk:
    def test_ok_when_enough_space(self, tmp_path):
        cfg = ProcdiagConfig(db_path=str(tmp_path / "data.db"))
        # Fake disk_usage: 100 GB free.
        fake_usage = MagicMock()
        fake_usage.free = 100 * 1024**3
        with patch("procdiag.doctor.shutil.disk_usage", return_value=fake_usage):
            result = _check_db_disk(cfg)
        assert result.name == "db_disk"
        assert result.status == "ok"
        assert "空き" in result.detail

    def test_degraded_when_low_space(self, tmp_path):
        cfg = ProcdiagConfig(db_path=str(tmp_path / "data.db"))
        fake_usage = MagicMock()
        fake_usage.free = int(cfg.retention.min_free_disk_mb * 1024**2) - 1
        with patch("procdiag.doctor.shutil.disk_usage", return_value=fake_usage):
            result = _check_db_disk(cfg)
        assert result.status == "degraded"
        assert "逼迫" in result.detail

    def test_shows_db_size_when_exists(self, tmp_path):
        db_path = tmp_path / "data.db"
        db_path.write_bytes(b"x" * 5_000_000)  # 5 MB
        cfg = ProcdiagConfig(db_path=str(db_path))
        fake_usage = MagicMock()
        fake_usage.free = 50 * 1024**3
        with patch("procdiag.doctor.shutil.disk_usage", return_value=fake_usage):
            result = _check_db_disk(cfg)
        assert result.status == "ok"
        assert "MB" in result.detail

    @skip_if_root
    def test_degraded_when_folder_is_not_writable(self, tmp_path, monkeypatch):
        folder = tmp_path / "ro"
        folder.mkdir()
        folder.chmod(0o555)
        try:
            check = _doctor(tmp_path, monkeypatch, "--db", str(folder / "p.db"))
            monkeypatch.chdir(tmp_path)
            text = CliRunner().invoke(
                cli, ["doctor", "--ascii", "--db", str(folder / "p.db")]
            )
        finally:
            folder.chmod(0o755)
        assert check["db_disk"]["status"] == "degraded"
        assert "書き込めません" in check["db_disk"]["detail"]
        assert "記録は可能" not in text.output

    @skip_if_root
    def test_degraded_when_db_file_is_read_only(self, tmp_path, monkeypatch):
        db = tmp_path / "p.db"
        with Storage(db) as store:
            store.set_meta("hostname", "x")
        db.chmod(0o444)
        check = _doctor(tmp_path, monkeypatch, "--db", str(db))["db_disk"]
        assert check["status"] == "degraded"
        assert "書き込めません" in check["detail"]

    @skip_if_root
    def test_missing_folder_judged_by_nearest_existing_parent(
        self, tmp_path, monkeypatch
    ):
        folder = tmp_path / "ro"
        folder.mkdir()
        folder.chmod(0o555)
        try:
            db = folder / "new" / "p.db"
            check = _doctor(tmp_path, monkeypatch, "--db", str(db))["db_disk"]
        finally:
            folder.chmod(0o755)
        assert check["status"] == "degraded"
        assert "書き込めません" in check["detail"]
        assert not (folder / "new").exists()

    def test_does_not_create_the_db_folder(self, tmp_path, monkeypatch):
        db = tmp_path / "typo" / "nested" / "p.db"
        check = _doctor(tmp_path, monkeypatch, "--db", str(db))["db_disk"]
        assert check["status"] == "ok"
        assert not (tmp_path / "typo").exists()

    def test_bundle_does_not_create_the_db_folder(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        create_bundle(
            ProcdiagConfig(db_path=str(tmp_path / "missing" / "p.db")),
            out=tmp_path / "b.tar.gz",
            snapshot_sample_sec=0.0,
        )
        assert not (tmp_path / "missing").exists()

    def test_degraded_below_configured_min_free_disk(self, tmp_path, monkeypatch):
        (tmp_path / "config.py").write_text(
            "from procdiag.config import ProcdiagConfig, RetentionConfig\n"
            f"config = ProcdiagConfig(db_path={str(tmp_path / 'p.db')!r},"
            " retention=RetentionConfig(min_free_disk_mb=1e9))\n"
        )
        check = _doctor(tmp_path, monkeypatch)["db_disk"]
        assert check["status"] == "degraded"
        assert "1000000000 MB" in check["detail"]

    def test_ok_above_default_min_free_disk(self, tmp_path, monkeypatch):
        fake_usage = MagicMock(free=800 * 1024**2)
        with patch("procdiag.doctor.shutil.disk_usage", return_value=fake_usage):
            check = _doctor(tmp_path, monkeypatch, "--db", str(tmp_path / "p.db"))
        assert check["db_disk"]["status"] == "ok"
        assert "512 MB" in check["db_disk"]["detail"]

    def test_exception_returns_degraded(self, tmp_path):
        cfg = ProcdiagConfig(db_path=str(tmp_path / "data.db"))
        with patch(
            "procdiag.doctor.shutil.disk_usage",
            side_effect=OSError("no space"),
        ):
            result = _check_db_disk(cfg)
        assert result.status == "degraded"
        assert "予期しない例外" in result.detail

    def test_degraded_when_the_db_path_is_a_directory(self, tmp_path, monkeypatch):
        (tmp_path / "adir").mkdir()
        check = _doctor(tmp_path, monkeypatch, "--db", str(tmp_path / "adir"))
        assert check["db_disk"]["status"] == "degraded"
        assert "ディレクトリ" in check["db_disk"]["detail"]

    def test_degraded_when_the_db_folder_is_a_dangling_link(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "usb").symlink_to(tmp_path / "unplugged")
        db = tmp_path / "usb" / "p.db"
        check = _doctor(tmp_path, monkeypatch, "--db", str(db))["db_disk"]
        record = CliRunner().invoke(
            cli, ["record", "--db", str(db), "--duration", "1s"]
        )
        assert record.exit_code != 0
        assert check["status"] == "degraded"
        assert str(tmp_path / "usb") in check["detail"]

    def test_degraded_when_the_db_is_a_link_to_a_missing_folder(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "p.db").symlink_to(tmp_path / "unplugged" / "p.db")
        check = _doctor(tmp_path, monkeypatch, "--db", str(tmp_path / "p.db"))
        assert check["db_disk"]["status"] == "degraded"

    def test_ok_when_the_db_is_a_link_into_an_existing_folder(
        self, tmp_path, monkeypatch
    ):
        (tmp_path / "real").mkdir()
        (tmp_path / "p.db").symlink_to(tmp_path / "real" / "p.db")
        check = _doctor(tmp_path, monkeypatch, "--db", str(tmp_path / "p.db"))
        assert check["db_disk"]["status"] == "ok"

    @skip_if_root
    def test_a_relative_db_path_is_shown_in_full(self, tmp_path, monkeypatch):
        folder = tmp_path / "ro"
        folder.mkdir()
        folder.chmod(0o555)
        try:
            monkeypatch.chdir(folder)
            result = _check_db_disk(ProcdiagConfig(db_path="procdiag.db"))
        finally:
            folder.chmod(0o755)
        assert result.status == "degraded"
        assert str(folder) in result.detail
        assert not result.detail.startswith(".")

    @staticmethod
    def _old_place(tmp_path, monkeypatch) -> tuple[Path, Path]:
        """``(old DB, config)``: the DB exists only where an older procdiag kept it."""
        config = tmp_path / "etc" / "config.py"
        config.parent.mkdir()
        config.write_text(
            "from procdiag.config import ProcdiagConfig\n"
            'config = ProcdiagConfig(db_path="./procdiag.db")\n',
            encoding="utf-8",
        )
        old = tmp_path / "home" / "procdiag.db"
        old.parent.mkdir()
        Storage(old).close()
        monkeypatch.chdir(old.parent)
        return old, config

    @skip_if_root
    def test_the_old_place_notice_keeps_the_writability_check(
        self, tmp_path, monkeypatch
    ):
        old, config = self._old_place(tmp_path, monkeypatch)
        old.parent.chmod(0o555)
        try:
            result = CliRunner().invoke(
                cli, ["doctor", "--config", str(config), "--format", "json"]
            )
        finally:
            old.parent.chmod(0o755)
        (check,) = [c for c in json.loads(result.stdout) if c["name"] == "db_disk"]
        assert str(old) in check["detail"]
        assert "書き込めません" in check["detail"]

    def test_the_old_place_notice_keeps_the_free_space_check(
        self, tmp_path, monkeypatch
    ):
        old, config = self._old_place(tmp_path, monkeypatch)
        with patch("procdiag.doctor.shutil.disk_usage", return_value=MagicMock(free=1)):
            result = CliRunner().invoke(
                cli, ["doctor", "--config", str(config), "--format", "json"]
            )
        (check,) = [c for c in json.loads(result.stdout) if c["name"] == "db_disk"]
        assert check["status"] == "degraded"
        assert str(old) in check["detail"]
        assert "逼迫" in check["detail"]


# ===========================================================================
# disk_uuid
# ===========================================================================


class TestCheckDiskUuid:
    def test_ok_when_udev_links_a_filesystem(self, tmp_path, monkeypatch):
        (tmp_path / "1A2B-3C4D").write_text("")
        monkeypatch.setattr("procdiag.samplers.disk._BY_UUID", str(tmp_path))
        assert _check_disk_uuid().status == "ok"

    @pytest.mark.parametrize("exists", [True, False])
    def test_says_which_rules_cannot_tell_a_swap_without_the_links(
        self, tmp_path, monkeypatch, exists
    ):
        folder = tmp_path if exists else tmp_path / "absent"
        monkeypatch.setattr("procdiag.samplers.disk._BY_UUID", str(folder))
        check = _check_disk_uuid()
        assert check.status == "info"
        for rule_id in ("DISK-FULL-01", "DISK-INODE-01", "FS-READONLY-01"):
            assert rule_id in check.detail


# ===========================================================================
# run_doctor — integration
# ===========================================================================


class TestRunDoctor:
    def test_returns_11_checks(self, default_config):
        checks = run_doctor(
            default_config,
            proc_root=PROC_TREE,
            cgroup_root=CGROUP_TREE,
        )
        assert len(checks) == 11

    def test_check_names_in_order(self, default_config):
        checks = run_doctor(
            default_config,
            proc_root=PROC_TREE,
            cgroup_root=CGROUP_TREE,
        )
        names = [c.name for c in checks]
        assert names == [
            "psi",
            "cgroup_v2",
            "root",
            "io_counters",
            "smaps",
            "journal",
            "sensors",
            "disk_uuid",
            "db_disk",
            "config_security",
            "budget",
        ]

    def test_psi_ok_with_proc_tree(self, default_config):
        checks = run_doctor(
            default_config,
            proc_root=PROC_TREE,
            cgroup_root=CGROUP_TREE,
        )
        psi = next(c for c in checks if c.name == "psi")
        assert psi.status == "ok"

    def test_psi_degraded_without_pressure(self, default_config):
        checks = run_doctor(
            default_config,
            proc_root=PROC_TREE_NOPSI,
            cgroup_root=CGROUP_TREE,
        )
        psi = next(c for c in checks if c.name == "psi")
        assert psi.status == "degraded"

    def test_cgroup_ok_with_cgroup_tree(self, default_config):
        checks = run_doctor(
            default_config,
            proc_root=PROC_TREE,
            cgroup_root=CGROUP_TREE,
        )
        cg = next(c for c in checks if c.name == "cgroup_v2")
        assert cg.status == "ok"

    def test_cgroup_degraded_with_v1_tree(self, default_config):
        checks = run_doctor(
            default_config,
            proc_root=PROC_TREE,
            cgroup_root=CGROUP_TREE_V1,
        )
        cg = next(c for c in checks if c.name == "cgroup_v2")
        assert cg.status == "degraded"

    def test_all_statuses_are_valid(self, default_config):
        checks = run_doctor(default_config)
        for c in checks:
            assert c.status in (
                "ok",
                "degraded",
                "info",
            ), f"{c.name} has invalid status {c.status!r}"

    def test_always_completes_with_exception_in_check(self, default_config):
        """Doctor must complete even if an error occurs inside a check.

        Each individual check function wraps its logic in try/except so that
        an unexpected exception inside it returns a degraded/info result rather
        than propagating.  We test this by injecting a failure into the
        psutil layer used by _check_sensors and _check_io_counters.
        """
        with patch(
            "procdiag.doctor.psutil.sensors_temperatures",
            side_effect=RuntimeError("bad sensor"),
        ):
            checks = run_doctor(
                default_config,
                proc_root=PROC_TREE,
                cgroup_root=CGROUP_TREE,
            )
        assert len(checks) == 11
        sensors = next(c for c in checks if c.name == "sensors")
        # sensors exceptions are caught → info status.
        assert sensors.status == "info"

    def test_smoke_real_machine(self):
        """Smoke test: run_doctor on the real machine returns 11 checks without exception."""
        checks = run_doctor(ProcdiagConfig())
        assert len(checks) == 11
        for c in checks:
            assert isinstance(c, DoctorCheck)
            assert c.status in ("ok", "degraded", "info")
            assert c.name
            assert c.label
            assert c.detail


# ===========================================================================
# CLI: procdiag doctor
# ===========================================================================


class TestDoctorCli:
    def test_text_output_contains_symbols(self, runner, tmp_path):
        """Text output must contain at least one status symbol."""
        result = runner.invoke(cli, ["doctor"])
        assert result.exit_code in (0, 2)
        # At least one symbol should appear.
        assert any(sym in result.output for sym in ("✔", "⚠", "ℹ"))

    def test_text_output_contains_summary(self, runner):
        result = runner.invoke(cli, ["doctor"])
        assert result.exit_code in (0, 2)
        # Summary line must mention either "降格" or "すべての観測能力".
        assert "降格" in result.output or "すべての観測能力" in result.output

    def test_json_output_is_parseable(self, runner):
        result = runner.invoke(cli, ["doctor", "--format", "json"])
        assert result.exit_code in (0, 2)
        data = json.loads(result.output)
        assert isinstance(data, list)
        assert len(data) == 11
        for item in data:
            assert "name" in item
            assert "label" in item
            assert "status" in item
            assert "detail" in item

    def test_exit_0_when_all_ok(self, runner):
        """If no degraded checks → exit 0."""

        def all_ok(config, *, proc_root=None, cgroup_root=None, config_path=None):
            return [
                DoctorCheck(name=n, label=n, status="ok", detail="ok")
                for n in (
                    "psi",
                    "cgroup_v2",
                    "root",
                    "io_counters",
                    "smaps",
                    "journal",
                    "sensors",
                    "db_disk",
                )
            ]

        import procdiag.doctor as doc_mod

        orig = doc_mod.run_doctor
        doc_mod.run_doctor = all_ok
        try:
            result = runner.invoke(cli, ["doctor"])
        finally:
            doc_mod.run_doctor = orig

        assert result.exit_code == 0
        assert "すべての観測能力" in result.output

    def test_exit_2_when_degraded(self, runner):
        """If any check is degraded → exit 2."""

        def one_degraded(config, *, proc_root=None, cgroup_root=None, config_path=None):
            return [
                DoctorCheck(
                    name="psi",
                    label="PSI",
                    status="degraded",
                    detail="PSI 非対応",
                )
            ]

        import procdiag.doctor as doc_mod

        orig = doc_mod.run_doctor
        doc_mod.run_doctor = one_degraded
        try:
            result = runner.invoke(cli, ["doctor"])
        finally:
            doc_mod.run_doctor = orig

        assert result.exit_code == 2
        assert "1 件の降格" in result.output

    def test_json_exit_2_when_degraded(self, runner):
        """JSON output also exits 2 when degraded."""

        def one_degraded(config, *, proc_root=None, cgroup_root=None, config_path=None):
            return [
                DoctorCheck(
                    name="psi",
                    label="PSI",
                    status="degraded",
                    detail="PSI 非対応",
                )
            ]

        import procdiag.doctor as doc_mod

        orig = doc_mod.run_doctor
        doc_mod.run_doctor = one_degraded
        try:
            result = runner.invoke(cli, ["doctor", "--format", "json"])
        finally:
            doc_mod.run_doctor = orig

        assert result.exit_code == 2
        data = json.loads(result.output)
        assert data[0]["status"] == "degraded"

    def test_db_path_override(self, runner, tmp_path):
        """--db overrides config.db_path and is passed to run_doctor."""
        captured: list = []

        def capture(config, *, proc_root=None, cgroup_root=None, config_path=None):
            captured.append(config.db_path)
            return [
                DoctorCheck(
                    name="psi",
                    label="PSI",
                    status="ok",
                    detail="ok",
                )
            ]

        import procdiag.doctor as doc_mod

        orig = doc_mod.run_doctor
        db_path = str(tmp_path / "custom.db")
        doc_mod.run_doctor = capture
        try:
            result = runner.invoke(cli, ["doctor", "--db", db_path])
        finally:
            doc_mod.run_doctor = orig

        assert result.exit_code == 0
        assert captured[0] == db_path

    def test_doctor_appears_in_help(self, runner):
        """doctor must be visible in the main --help listing."""
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "doctor" in result.output

    def test_doctor_help_shows_options(self, runner):
        result = runner.invoke(cli, ["doctor", "--help"])
        assert result.exit_code == 0
        assert "--config" in result.output
        assert "--db" in result.output
        assert "--format" in result.output


# ---------------------------------------------------------------------------
# config security check (issue #5 §4-3)
# ---------------------------------------------------------------------------


class TestCheckConfigSecurity:
    def test_missing_config_is_info(self, tmp_path):
        c = _check_config_security(str(tmp_path / "nope.py"))
        assert c.name == "config_security"
        assert c.status == "info"

    def test_unexpected_error_is_info(self):
        # A path containing a null byte makes Path operations raise → the check
        # is advisory, so it degrades to info rather than failing the run.
        c = _check_config_security("bad\x00path")
        assert c.status == "info"

    def test_world_writable_config_is_degraded(self, tmp_path):
        p = tmp_path / "config.py"
        p.write_text("config = None\n", encoding="utf-8")
        os.chmod(p, 0o666)
        c = _check_config_security(str(p))
        assert c.status == "degraded"

    def test_safe_config_is_ok(self, tmp_path):
        p = tmp_path / "config.py"
        p.write_text("config = None\n", encoding="utf-8")
        os.chmod(p, 0o600)
        c = _check_config_security(str(p))
        assert c.status == "ok"

    def test_run_doctor_includes_config_security(self, default_config, tmp_path):
        p = tmp_path / "config.py"
        p.write_text("config = None\n", encoding="utf-8")
        os.chmod(p, 0o600)
        checks = run_doctor(
            default_config,
            proc_root=PROC_TREE,
            cgroup_root=CGROUP_TREE,
            config_path=str(p),
        )
        assert any(c.name == "config_security" for c in checks)
        assert len(checks) == 11
