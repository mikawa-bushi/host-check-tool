"""Spikes and the registries expire with the rollups that refer to them."""

from __future__ import annotations

import os
import sqlite3
import time
from pathlib import Path

import pytest

from procdiag.storage import Storage, make_row

DAY = 86400.0


@pytest.fixture
def db(tmp_path) -> Path:
    return tmp_path / "retention.db"


def _sample(store: Storage, proc_id: int, ts: float, pid: int = 100) -> None:
    values = dict.fromkeys(("pss", "num_fds", "io_read_delta", "io_write_delta"))
    row = make_row(
        "proc_samples",
        rss_file=None,
        ts=ts,
        proc_id=proc_id,
        pid=pid,
        cpu_pct=1.0,
        rss=1000,
        num_threads=1,
        **values,
    )
    store.buffer("proc_samples", [row])


def _run(store: Storage, name: str, start: float, end: float) -> int:
    """Record *name* from *start* to *end*, a sample a minute; its proc_id."""
    proc_id = store.proc_id_for(name, f"hash-{name}", f"{name} --flag", start)
    ts = start
    while ts <= end:
        _sample(store, proc_id, ts)
        ts += 60.0
    store.flush()
    store.rollup_incremental()
    return proc_id


def _names(store: Storage) -> set[str]:
    return {i.name for i in store.proc_identities().values()}


def _spike(store: Storage, ts: float, payload: str = "{}") -> None:
    store.record_spike(
        trigger_type="cpu", psi_snapshot="{}", top_processes=payload, top_cgroups="[]"
    )
    with store.conn:
        store.conn.execute(
            "UPDATE spike_events SET ts = ? WHERE event_id = last_insert_rowid()", (ts,)
        )


def test_spikes_expire_with_the_rollups(db):
    now = time.time()
    with Storage(db) as store:
        _spike(store, now - 91 * DAY)
        _spike(store, now - 89 * DAY)

        store.retention(raw="48h", rollup="90d")

        assert [round((now - r["ts"]) / DAY) for r in store.rows("spike_events")] == [
            89
        ]


def test_old_spikes_give_way_to_the_size_limit(db):
    now = time.time()
    with Storage(db) as store:
        for i in range(400):
            _spike(store, now - 40 * DAY + i, payload=os.urandom(10_000).hex())

        result = store.enforce_size_budget(max_bytes=2_000_000, min_free_bytes=None)

        assert result["size_after"] <= 2_000_000
        assert store.rows("spike_events") == []


def test_a_program_not_seen_for_the_rollup_retention_is_forgotten(db):
    now = time.time()
    with Storage(db) as store:
        _run(store, "gone", now - 100 * DAY, now - 100 * DAY + 600)
        store.cg_id_for("system.slice/docker-gone.scope", now - 100 * DAY)
        _run(store, "recent", now - 10 * DAY, now - 10 * DAY + 600)
        store.cg_id_for("system.slice/recent.service", now - 10 * DAY)

        store.retention(raw="48h", rollup="90d")

        assert _names(store) == {"recent"}
        units = [r["unit_path"] for r in store.rows("cgroup_registry")]
        assert units == ["system.slice/recent.service"]


def test_a_program_that_runs_for_longer_than_the_retention_keeps_its_name(db):
    """It was registered 100 days ago and has been running since."""
    now = time.time()
    with Storage(db) as store:
        proc_id = _run(store, "server", now - 100 * DAY, now - 100 * DAY + 600)
        for day in (60, 20, 1):
            _sample(store, proc_id, now - day * DAY)
            store.flush()
            store.rollup_incremental()

        store.retention(raw="48h", rollup="90d")

        assert store.proc_name(proc_id) == "server"


def test_prune_everything_keeps_the_programs_being_recorded(db):
    """``procdiag prune`` runs beside the recorder, which goes on using the ids."""
    now = time.time()
    with Storage(db) as store:
        _run(store, "ended", now - 5 * DAY, now - 5 * DAY + 600)
        _run(store, "running", now - 5 * DAY, now - 5 * DAY + 600)
        _run(store, "running", now - 180, now)

        store.retention(raw="0s", rollup="0s")
        store.retention(raw="0s", rollup="0s")

        assert _names(store) >= {"running"}


def test_the_programs_of_the_newest_scan_stay_after_a_long_suspend(db):
    """The retention may run before the first minute after it is rolled up."""
    now = time.time()
    with Storage(db) as store:
        proc_id = _run(store, "editor", now - 100 * DAY, now - 100 * DAY + 600)
        _sample(store, proc_id, now)
        store.flush()

        store.retention(raw="48h", rollup="90d")

        assert store.proc_name(proc_id) == "editor"


def test_a_program_that_comes_back_after_another_process_pruned_gets_a_name(db):
    now = time.time()
    with Storage(db) as recorder:
        _run(recorder, "monthly", now - 100 * DAY, now - 100 * DAY + 600)
        recorder.cg_id_for("system.slice/monthly.service", now - 100 * DAY)
        with Storage(db) as prune:
            prune.retention(raw="48h", rollup="90d")

        proc_id = _run(recorder, "monthly", now - 120, now)
        cg_id = recorder.cg_id_for("system.slice/monthly.service", now)

        assert recorder.proc_name(proc_id) == "monthly"
        assert recorder.cg_unit_path(cg_id) == "system.slice/monthly.service"


def test_a_db_from_before_schema_9_learns_when_its_programs_were_last_seen(db):
    """Those versions kept the start of a program's newest process as last_seen."""
    now = time.time()
    with Storage(db) as store:
        proc_id = _run(store, "server", now - 30 * DAY, now - 30 * DAY + 600)
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE proc_registry SET last_seen = ?", (now - 200 * DAY,))
        conn.execute("UPDATE meta SET value = '8' WHERE key = 'schema_version'")
    conn.close()

    with Storage(db) as store:
        store.retention(raw="48h", rollup="90d")

        assert store.proc_name(proc_id) == "server"


def test_a_program_keeps_its_name_while_its_raw_samples_are_kept(db):
    """Without the name, the next new program would get the id and the rows."""
    now = time.time()
    with Storage(db) as store:
        proc_id = _run(store, "backup", now - 40 * 3600, now - 40 * 3600 + 600)
        cg_id = store.cg_id_for("system.slice/backup.service", now - 40 * 3600)

        store.retention(raw="48h", rollup="1d")

        assert store.proc_name(proc_id) == "backup"
        assert store.cg_unit_path(cg_id) == "system.slice/backup.service"


def test_a_program_that_has_just_come_back_survives_a_prune_by_another_process(db):
    """The recorder holds its first rows in memory for up to a minute."""
    now = time.time()
    with Storage(db) as recorder:
        _run(recorder, "weekly", now - 10 * DAY, now - 10 * DAY + 600)
        recorder.cg_id_for("system.slice/weekly.service", now - 10 * DAY)
        recorder.flush()

        proc_id = recorder.proc_id_for("weekly", "hash-weekly", "weekly --flag", now)
        cg_id = recorder.cg_id_for("system.slice/weekly.service", now)
        with Storage(db) as prune:
            prune.retention(raw="48h", rollup="7d")

        assert recorder.proc_name(proc_id) == "weekly"
        assert recorder.cg_unit_path(cg_id) == "system.slice/weekly.service"
