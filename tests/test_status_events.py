"""What ``procdiag status`` shows: the recent events that happened, not the start-up
notes, and the period that was recorded."""

from __future__ import annotations

import time

from procdiag.core import Capability
from procdiag.core.util import humanize_duration
from procdiag.status import TIME_FMT, collect_status
from procdiag.storage import TABLE_COLUMNS, Storage, make_row


def test_what_a_session_could_not_observe_does_not_fill_the_recent_events(tmp_path):
    with Storage(tmp_path / "status.db") as store:
        for capability in (
            Capability.PSI,
            Capability.CGROUP_V2,
            Capability.KERNEL_LOG,
            Capability.SYSTEMD,
            Capability.THERMAL,
        ):
            store.record_unobserved(capability, f"{capability.value}: 読めません")
        store.record_event("gap", "12.0s ジョブt1_system")
        store.record_event("stopped", "正常終了")

        events = collect_status(store)["recent_events"]

    assert [e["kind"] for e in events] == ["gap", "stopped"]


def _system_rows(store, *stamps: float) -> None:
    empty = dict.fromkeys(TABLE_COLUMNS["sys_samples"])
    store.buffer(
        "sys_samples", [make_row("sys_samples", **{**empty, "ts": t}) for t in stamps]
    )
    store.flush()
    store.rollup_incremental()


def test_the_period_starts_at_the_first_sample_not_at_its_minute(tmp_path):
    """A recording of 62 s that began 29 s into a minute reads 62 s, not 91 s."""
    minute = time.time() // 60 * 60 - 600
    with Storage(tmp_path / "p.db") as store:
        _system_rows(store, minute + 29, minute + 60, minute + 91)
        info = collect_status(store)

        assert store.counts()["sys_rollup_1m"] >= 1
    assert info["start"] == time.strftime(TIME_FMT, time.localtime(minute + 29))
    assert info["end"] == time.strftime(TIME_FMT, time.localtime(minute + 91))
    assert info["span"] == humanize_duration(62)


def test_the_period_reaches_back_to_rollups_older_than_the_samples(tmp_path):
    minute = time.time() // 60 * 60 - 7200
    with Storage(tmp_path / "p.db") as store:
        _system_rows(store, minute + 29, minute + 60, minute + 3629)
        store.conn.execute("DELETE FROM sys_samples WHERE ts < ?", (minute + 3600,))
        store.conn.commit()
        info = collect_status(store)

    assert info["start"] == time.strftime(TIME_FMT, time.localtime(minute))
