"""Tests for procdiag.samplers.disk (T04).

Two test areas:

1. ``collect`` — smoke-tests against the real machine:
   * Returns at least one ``disk_samples`` SampleBatch.
   * Every row has exactly 4 columns (ts, mountpoint, total, used).
   * The root filesystem "/" is present in the collected mount points.

2. ``collect_dirs`` — unit-tests using a synthetic directory tree:
   * Correct size aggregation matches ``os.stat`` ground truth.
   * A ``time_budget_sec=0`` budget causes immediate cut-off with
     ``is_estimate=1``.
   * ``PermissionError`` on a sub-directory is silently skipped.
"""

from __future__ import annotations

import os
import subprocess
from collections import namedtuple

import pytest

from procdiag.config import ProcdiagConfig, SamplingConfig, WatchDir
from procdiag.core.sampler import RunContext
from procdiag.samplers.disk import DiskSampler, _scan_dir
from procdiag.storage import TABLE_COLUMNS

# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------


def _make_ctx(watch_dirs: list[WatchDir] | None = None) -> RunContext:
    sampling = SamplingConfig(watch_dirs=watch_dirs or [])
    cfg = ProcdiagConfig(sampling=sampling)
    return RunContext(cfg)


# ---------------------------------------------------------------------------
# collect() — real-machine smoke tests
# ---------------------------------------------------------------------------


class TestDiskCollect:
    def test_returns_samplebatch(self):
        sampler = DiskSampler()
        ctx = _make_ctx()
        batches = sampler.collect(ctx)
        assert len(batches) == 1
        batch = batches[0]
        assert batch.table == "disk_samples"

    def test_row_column_count(self):
        sampler = DiskSampler()
        ctx = _make_ctx()
        batch = sampler.collect(ctx)[0]
        # At minimum the root filesystem must be present, with every column.
        width = len(TABLE_COLUMNS["disk_samples"])
        assert len(batch.rows) >= 1, "少なくとも1パーティションが必要"
        for row in batch.rows:
            assert len(row) == width, f"列数が不正 (期待{width}, 実際{len(row)}): {row}"

    def test_root_filesystem_present(self):
        sampler = DiskSampler()
        ctx = _make_ctx()
        batch = sampler.collect(ctx)[0]
        mountpoints = [row[1] for row in batch.rows]
        assert "/" in mountpoints, f"'/' が見当たりません: {mountpoints}"

    def test_ts_is_float(self):
        sampler = DiskSampler()
        ctx = _make_ctx()
        batch = sampler.collect(ctx)[0]
        for row in batch.rows:
            assert isinstance(row[0], float), f"ts が float でない: {row[0]}"

    def test_total_and_used_positive(self):
        sampler = DiskSampler()
        ctx = _make_ctx()
        batch = sampler.collect(ctx)[0]
        for row in batch.rows:
            r = dict(zip(TABLE_COLUMNS["disk_samples"], row))
            mp, total, used, avail = r["mountpoint"], r["total"], r["used"], r["avail"]
            assert total > 0, f"{mp}: total={total}"
            assert used >= 0, f"{mp}: used={used}"
            assert used + avail <= total, f"{mp}: used={used} + avail={avail} > {total}"
            assert r["read_only"] in (0, 1)
            if r["inodes_total"] is not None:
                assert 0 <= r["inodes_used"] <= r["inodes_total"]


class TestMountState:
    def test_read_only_flag_parsed_from_options(self):
        from procdiag.samplers.disk import is_read_only

        assert is_read_only("ro,relatime")
        assert not is_read_only("rw,relatime,errors=remount-ro")
        assert not is_read_only("")

    def test_inode_usage_not_applicable_when_fs_reports_zero(self, monkeypatch):
        import procdiag.samplers.disk as disk_mod

        class _St:
            f_files = 0
            f_ffree = 0

        monkeypatch.setattr(disk_mod.os, "statvfs", lambda p: _St())
        assert disk_mod._inode_usage("/") == (None, None)


_Part = namedtuple("_Part", "device mountpoint fstype opts")
_Usage = namedtuple("_Usage", "total used free percent")


class TestFilesystemUuid:
    """The UUID udev links in /dev/disk/by-uuid, recorded with each mount."""

    @staticmethod
    def _host(tmp_path):
        """Device nodes, by-uuid links and mount points under *tmp_path*."""
        dev = tmp_path / "dev"
        (dev / "mapper").mkdir(parents=True)
        for node in ("sdb1", "sdc1", "dm-0"):
            (dev / node).write_text("")
        (dev / "mapper" / "vg-data").symlink_to("../dm-0")
        by_uuid = dev / "disk" / "by-uuid"
        by_uuid.mkdir(parents=True)
        (by_uuid / "1A2B-3C4D").symlink_to("../../sdb1")
        (by_uuid / "ae0d3630-b70f-41a7-9b7c-674cac16fd0a").symlink_to("../../dm-0")
        for mount in ("usb", "data", "other", "tank"):
            (tmp_path / "mnt" / mount).mkdir(parents=True)
        return dev, by_uuid

    @staticmethod
    def _collect(monkeypatch, tmp_path, by_uuid, parts):
        import procdiag.samplers.disk as disk_mod

        monkeypatch.setattr(disk_mod, "_BY_UUID", str(by_uuid), raising=False)
        monkeypatch.setattr(
            disk_mod.psutil,
            "disk_partitions",
            lambda all=False: [
                _Part(device, str(tmp_path / "mnt" / mount), fstype, "rw")
                for device, mount, fstype in parts
            ],
        )
        monkeypatch.setattr(
            disk_mod.psutil, "disk_usage", lambda mp: _Usage(100, 40, 60, 40.0)
        )
        monkeypatch.setattr(disk_mod, "_inode_usage", lambda mp: (None, None))
        (batch,) = DiskSampler().collect(_make_ctx())
        rows = [dict(zip(TABLE_COLUMNS["disk_samples"], row)) for row in batch.rows]
        return {r["mountpoint"].rsplit("/", 1)[-1]: r.get("fs_uuid") for r in rows}

    def test_each_mount_records_the_uuid_of_its_device(self, tmp_path, monkeypatch):
        dev, by_uuid = self._host(tmp_path)

        uuids = self._collect(
            monkeypatch,
            tmp_path,
            by_uuid,
            [
                (str(dev / "sdb1"), "usb", "vfat"),
                (str(dev / "mapper" / "vg-data"), "data", "ext4"),
                (str(dev / "sdc1"), "other", "ext4"),
                ("tank/data", "tank", "zfs"),
            ],
        )

        assert uuids == {
            "usb": "1A2B-3C4D",
            "data": "ae0d3630-b70f-41a7-9b7c-674cac16fd0a",
            "other": None,
            "tank": None,
        }

    def test_a_stick_swapped_between_two_samples_records_the_new_uuid(
        self, tmp_path, monkeypatch
    ):
        dev, by_uuid = self._host(tmp_path)
        parts = [(str(dev / "sdb1"), "usb", "vfat")]
        before = self._collect(monkeypatch, tmp_path, by_uuid, parts)

        (by_uuid / "1A2B-3C4D").unlink()
        (by_uuid / "5E6F-7081").symlink_to("../../sdb1")
        after = self._collect(monkeypatch, tmp_path, by_uuid, parts)

        assert (before, after) == ({"usb": "1A2B-3C4D"}, {"usb": "5E6F-7081"})

    def test_no_uuid_is_recorded_without_the_by_uuid_links(self, tmp_path, monkeypatch):
        dev, _ = self._host(tmp_path)

        uuids = self._collect(
            monkeypatch,
            tmp_path,
            tmp_path / "no-udev",
            [(str(dev / "sdb1"), "usb", "vfat")],
        )

        assert uuids == {"usb": None}


# ---------------------------------------------------------------------------
# collect_dirs() — unit tests with synthetic tree
# ---------------------------------------------------------------------------


class TestCollectDirs:
    def test_size_is_what_du_says(self, tmp_path):
        sub = tmp_path / "sub"
        sub.mkdir()
        for i, sz in enumerate([100, 200, 50]):
            (sub / f"file{i}.dat").write_bytes(b"x" * sz)
        (tmp_path / "top.dat").write_bytes(b"y" * 300_000)
        os.link(tmp_path / "top.dat", sub / "same-file.dat")
        with open(tmp_path / "sparse.dat", "wb") as f:
            f.truncate(1 << 30)

        du = subprocess.run(
            ["du", "-skx", str(tmp_path)], capture_output=True, text=True, check=True
        )
        expected_total = int(du.stdout.split()[0]) * 1024

        wd = WatchDir(path=str(tmp_path), time_budget_sec=30.0)
        ctx = _make_ctx([wd])

        sampler = DiskSampler()
        batches = sampler.collect_dirs(ctx)

        assert len(batches) == 1
        batch = batches[0]
        assert batch.table == "dir_samples"
        assert len(batch.rows) == 1

        ts, path, size_bytes, is_estimate = batch.rows[0]
        assert path == str(tmp_path)
        assert size_bytes == expected_total
        assert is_estimate == 0

    def test_a_sparse_file_counts_only_what_it_occupies(self, tmp_path):
        with open(tmp_path / "disk.img", "wb") as f:
            f.write(b"x" * 100_000)
            f.truncate(1 << 30)

        size, _ = _scan_dir(str(tmp_path), 30.0)

        assert 100_000 <= size < 1 << 20

    def test_a_file_with_two_names_counts_once(self, tmp_path):
        (tmp_path / "a").write_bytes(b"x" * 1_000_000)
        os.link(tmp_path / "a", tmp_path / "b")

        size, _ = _scan_dir(str(tmp_path), 30.0)

        assert 1_000_000 <= size < 1_500_000

    def test_an_empty_directory_is_read_not_unknown(self, tmp_path):
        empty_dir = tmp_path / "empty"
        empty_dir.mkdir()

        wd = WatchDir(path=str(empty_dir), time_budget_sec=30.0)
        ctx = _make_ctx([wd])
        sampler = DiskSampler()
        batch = sampler.collect_dirs(ctx)[0]

        ts, path, size_bytes, is_estimate = batch.rows[0]
        # ext4 gives a directory a block of its own, tmpfs none.
        assert 0 <= size_bytes <= 65536
        assert is_estimate == 0

    def test_time_budget_zero_triggers_estimate(self, tmp_path):
        """A budget of effectively 0 must set is_estimate=1."""
        # Create a moderately sized tree to ensure the walk cannot finish
        # within an essentially-zero budget.
        for i in range(20):
            (tmp_path / f"file{i}.dat").write_bytes(b"z" * 1024)

        # _scan_dir with time_budget_sec=0 — deadline is immediately in the
        # past so the very first check should abort.
        size, is_estimate = _scan_dir(str(tmp_path), 0.0)
        assert is_estimate is True

    def test_collect_dirs_budget_zero_is_estimate(self, tmp_path):
        """collect_dirs with time_budget_sec≈0 returns is_estimate=1."""
        for i in range(30):
            (tmp_path / f"f{i}").write_bytes(b"a" * 512)

        # Use a tiny positive value that will expire before the walk can finish.
        wd = WatchDir(path=str(tmp_path), time_budget_sec=1e-9)
        ctx = _make_ctx([wd])
        sampler = DiskSampler()
        batch = sampler.collect_dirs(ctx)[0]

        _ts, _path, _size, is_estimate = batch.rows[0]
        assert is_estimate == 1

    def test_multiple_watch_dirs_produce_multiple_rows(self, tmp_path):
        dir_a = tmp_path / "a"
        dir_b = tmp_path / "b"
        dir_a.mkdir()
        dir_b.mkdir()
        (dir_a / "fa").write_bytes(b"a" * 10)
        (dir_b / "fb").write_bytes(b"b" * 20)

        wds = [
            WatchDir(path=str(dir_a), time_budget_sec=30.0),
            WatchDir(path=str(dir_b), time_budget_sec=30.0),
        ]
        ctx = _make_ctx(wds)
        sampler = DiskSampler()
        batch = sampler.collect_dirs(ctx)[0]

        assert len(batch.rows) == 2
        paths = {row[1] for row in batch.rows}
        assert str(dir_a) in paths
        assert str(dir_b) in paths

    def test_row_column_order(self, tmp_path):
        """Verify the column contract: ts, path, size_bytes, is_estimate."""
        (tmp_path / "x").write_bytes(b"hello")
        wd = WatchDir(path=str(tmp_path), time_budget_sec=30.0)
        ctx = _make_ctx([wd])
        sampler = DiskSampler()
        batch = sampler.collect_dirs(ctx)[0]

        row = batch.rows[0]
        assert len(row) == 4
        ts, path, size_bytes, is_estimate = row
        assert isinstance(ts, float)
        assert isinstance(path, str)
        assert isinstance(size_bytes, int)
        assert is_estimate in (0, 1)

    def test_no_watch_dirs_returns_empty_rows(self):
        ctx = _make_ctx([])
        sampler = DiskSampler()
        batch = sampler.collect_dirs(ctx)[0]
        assert batch.rows == []

    @pytest.mark.skipif(
        os.getuid() == 0, reason="rootではパーミッションエラーが発生しない"
    )
    def test_permission_error_skipped(self, tmp_path):
        """Subdirectory with mode 000 must be silently skipped."""
        protected = tmp_path / "protected"
        protected.mkdir()
        (protected / "secret.dat").write_bytes(b"x" * 500)
        # Remove all permissions from the sub-directory.
        protected.chmod(0o000)

        visible = tmp_path / "visible.dat"
        visible.write_bytes(b"y" * 100)

        wd = WatchDir(path=str(tmp_path), time_budget_sec=30.0)
        ctx = _make_ctx([wd])
        sampler = DiskSampler()
        try:
            batch = sampler.collect_dirs(ctx)[0]
            ts, path, size_bytes, is_estimate = batch.rows[0]
            # The protected subtree is inaccessible; only visible.dat counts.
            # We do not assert the exact value because the protected dir entry
            # itself may or may not be counted depending on inode size, but the
            # call must not raise.
        finally:
            # Restore permissions so pytest cleanup can remove the tree.
            protected.chmod(0o700)

    def test_symlinks_not_followed(self, tmp_path):
        """Symbolic links to directories must not be followed."""
        real_dir = tmp_path / "real"
        real_dir.mkdir()
        (real_dir / "big.dat").write_bytes(b"x" * 1_000_000)

        link_dir = tmp_path / "link_to_real"
        link_dir.symlink_to(real_dir)

        wd = WatchDir(path=str(tmp_path), time_budget_sec=30.0)
        ctx = _make_ctx([wd])
        sampler = DiskSampler()
        batch = sampler.collect_dirs(ctx)[0]

        ts, path, size_bytes, is_estimate = batch.rows[0]
        assert (
            size_bytes < 1_500_000
        ), f"シンボリックリンクが辿られている疑い: size_bytes={size_bytes}"
