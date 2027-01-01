"""Spikes, gaps and other events that happen while the DB cannot be written."""

from __future__ import annotations

import json
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_recorder import (
    FakeClock,
    FakeSelfmeter,
    FakeTrigger,
    _AdvancingSleep,
    _make_config,
    _make_samplers,
)

from procdiag.recorder import Recorder
from procdiag.storage import Storage


@contextmanager
def _locked(db: Path):
    """Another process is in a write transaction."""
    other = sqlite3.connect(db, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        yield
    finally:
        other.execute("ROLLBACK")
        other.close()


class _LockFor(_AdvancingSleep):
    """Locks the DB before the first tick and frees it after *seconds*."""

    def __init__(self, clock: FakeClock, db: Path, seconds: float) -> None:
        super().__init__(clock)
        self._until = clock() + seconds
        self._lock = _locked(db)

    def start(self) -> None:
        self._lock.__enter__()

    def __call__(self, secs: float) -> None:
        super().__call__(secs)
        if self._lock is not None and self._clock() >= self._until:
            self._lock.__exit__(None, None, None)
            self._lock = None


def _record(tmp_path: Path, **collaborators) -> Path:
    """Record 2 fake seconds on a DB that is locked for the first one."""
    db = tmp_path / "rec.db"
    store = Storage(db)
    store.conn.execute("PRAGMA busy_timeout=0")
    clock = FakeClock(0.0)
    sleep = _LockFor(clock, db, 1.0)
    recorder = Recorder(
        _make_config(),
        storage=store,
        samplers=_make_samplers(),
        duration=2.0,
        clock=clock,
        sleep=sleep,
        on_start=sleep.start,
        **collaborators,
    )
    assert recorder.run() == 0
    store.close()
    return db


def _rows(db: Path, sql: str) -> list[tuple]:
    with Storage(db, read_only=True) as store:
        return [tuple(row) for row in store.conn.execute(sql)]


def test_a_spike_while_the_db_is_locked_is_kept(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level(logging.ERROR):
        db = _record(tmp_path, trigger=FakeTrigger(fire_on_call=2))

    assert not [r.getMessage() for r in caplog.records if r.exc_info]
    ((kind, top, event_id),) = _rows(
        db, "SELECT trigger_type, top_processes, event_id FROM spike_events"
    )
    assert kind == "memory"
    assert json.loads(top)["by_cpu"]
    assert event_id is not None


def test_a_gap_while_the_db_is_locked_is_kept(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    db = tmp_path / "rec.db"
    store = Storage(db)
    store.conn.execute("PRAGMA busy_timeout=0")
    recorder = Recorder(_make_config(), storage=store, samplers=_make_samplers())
    with caplog.at_level(logging.ERROR), _locked(db):
        recorder._on_gap(30.0, "t1_system")
    recorder._flush("interval")
    store.close()

    assert not [r.getMessage() for r in caplog.records if r.exc_info]
    assert _rows(db, "SELECT kind, detail FROM ops_events") == [
        ("gap", "30.0s ジョブt1_system")
    ]


def test_a_throttle_while_the_db_is_locked_is_kept(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    with caplog.at_level(logging.ERROR):
        db = _record(tmp_path, selfmeter=FakeSelfmeter(throttle_on_call=2))

    assert not [r.getMessage() for r in caplog.records if r.exc_info]
    assert _rows(db, "SELECT COUNT(*) FROM ops_events WHERE kind='throttle_down'") == [
        (1,)
    ]
