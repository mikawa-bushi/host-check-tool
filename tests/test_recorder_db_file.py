"""The DB file is moved, deleted, replaced or emptied while ``record`` runs."""

from __future__ import annotations

import os
import shutil
import signal
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable

import pytest

from procdiag.config import ProcdiagConfig, SamplingConfig
from procdiag.core.sampler import RunContext, SampleBatch, Sampler
from procdiag.recorder import Recorder
from procdiag.storage import TABLE_COLUMNS, Storage, make_row

_TICKS_BEFORE = 5
_DURATION = 8.0  # far longer than a recorder that notices needs


class _System(Sampler):
    """One ``sys_samples`` row per tick; *act* runs in the sixth."""

    name = "system"

    def __init__(self, act: Callable[[], object]) -> None:
        self._act = act
        self.ticks = 0

    def setup(self, ctx: RunContext) -> None:
        pass

    def collect(self, ctx: RunContext) -> list[SampleBatch]:
        self.ticks += 1
        if self.ticks == _TICKS_BEFORE + 1:
            self._act()
        empty = dict.fromkeys(TABLE_COLUMNS["sys_samples"])
        row = make_row("sys_samples", **{**empty, "ts": time.time()})
        return [SampleBatch(table="sys_samples", rows=[row])]


def _record(db: Path, act: Callable[[], object]) -> tuple[int, float]:
    """Record to *db*, do *act* on the way; the exit code and the seconds it took."""
    config = ProcdiagConfig(sampling=SamplingConfig(system_interval=0.1))
    recorder = Recorder(
        config, db_path=db, duration=_DURATION, samplers={"system": _System(act)}
    )
    started = time.monotonic()
    return recorder.run(), time.monotonic() - started


def _count(db: Path, table: str) -> int:
    with Storage(db, read_only=True) as store:
        assert store.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        return store.conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


@pytest.fixture
def db(tmp_path) -> Path:
    return tmp_path / "data" / "procdiag.db"


def test_a_deleted_db_ends_the_recording_with_an_error(db, caplog):
    code, seconds = _record(db, lambda: db.unlink())

    assert code == 1
    assert seconds < _DURATION / 2
    assert str(db) in caplog.text


def test_a_deleted_folder_ends_the_recording_with_an_error(db, caplog):
    code, seconds = _record(db, lambda: shutil.rmtree(db.parent))

    assert code == 1
    assert seconds < _DURATION / 2
    assert str(db) in caplog.text


def test_a_renamed_db_holds_everything_recorded(db):
    old = db.with_name("old.db")

    code, _ = _record(db, lambda: db.rename(old))

    assert code == 1
    assert _count(old, "sys_samples") > _TICKS_BEFORE
    assert not db.exists()


def test_a_reader_does_not_keep_rows_out_of_a_renamed_db(db):
    """A backup that is still reading keeps them in the -wal for a while."""
    old = db.with_name("old.db")
    readers = []

    def act() -> None:
        reader = sqlite3.connect(db, check_same_thread=False)
        reader.execute("BEGIN")
        reader.execute("SELECT COUNT(*) FROM sys_samples").fetchone()
        readers.append(threading.Timer(1.5, reader.close))
        db.rename(old)
        readers[0].start()

    code, _ = _record(db, act)
    readers[0].join()

    assert code == 1
    assert _count(old, "sys_samples") > _TICKS_BEFORE


def test_the_newest_rows_of_a_db_moved_to_another_disk_are_kept(db, tmp_path, caplog):
    """``mv`` copies the file there and deletes it here."""
    moved = tmp_path / "moved.db"

    def act() -> None:
        shutil.copyfile(db, moved)
        db.unlink()

    code, _ = _record(db, act)

    saved = db.with_name("procdiag.db-wal.saved")
    assert code == 1
    assert str(saved) in caplog.text
    assert not db.with_name("procdiag.db-wal").exists()
    saved.rename(tmp_path / "moved.db-wal")
    assert _count(moved, "sys_samples") > _TICKS_BEFORE


def test_a_db_deleted_just_before_the_stop_is_reported(db, caplog):
    def act() -> None:
        db.unlink()
        os.kill(os.getpid(), signal.SIGTERM)

    code, _ = _record(db, act)

    assert code == 1
    assert str(db) in caplog.text


@pytest.mark.parametrize("duration", [None, 3600.0], ids=["endless", "with_duration"])
def test_a_slow_tick_is_not_a_gap_when_no_sample_was_missed(db, duration):
    now = [0.0]

    class Slow(_System):
        def collect(self, ctx: RunContext) -> list[SampleBatch]:
            now[0] += 4.5
            if self.ticks == 2:
                recorder._stop.set()
            return super().collect(ctx)

    recorder = Recorder(
        ProcdiagConfig(sampling=SamplingConfig(system_interval=10.0)),
        db_path=db,
        duration=duration,
        samplers={"system": Slow(lambda: None)},
        clock=lambda: now[0],
        sleep=lambda seconds: now.__setitem__(0, now[0] + seconds),
    )

    assert recorder.run() == 0
    with Storage(db, read_only=True) as store:
        assert [e for e in store.rows("ops_events") if e["kind"] == "gap"] == []


def test_a_db_put_in_its_place_gets_none_of_the_recording(db, tmp_path):
    other = tmp_path / "other.db"
    with Storage(other) as store:
        store.record_event("kept", "")

    code, _ = _record(db, lambda: os.replace(other, db))

    assert code == 1
    assert _count(db, "ops_events") == 1
    assert _count(db, "sys_samples") == 0


def test_an_emptied_db_ends_the_recording_with_an_error(db, caplog):
    code, seconds = _record(db, lambda: os.truncate(db, 0))

    assert code == 1
    assert seconds < _DURATION / 2
    assert str(db) in caplog.text
    assert "Traceback" not in caplog.text


def test_a_vacuum_by_another_process_does_not_end_the_recording(db):
    def vacuum() -> None:
        with sqlite3.connect(db) as conn:
            conn.execute("VACUUM")
        conn.close()

    config = ProcdiagConfig(sampling=SamplingConfig(system_interval=0.1))
    recorder = Recorder(
        config, db_path=db, duration=1.5, samplers={"system": _System(vacuum)}
    )

    assert recorder.run() == 0
    assert _count(db, "sys_samples") > _TICKS_BEFORE
