"""SQLite time-series store with buffered writes, incremental rollup, and retention.

Follows the netdiag ``storage.py`` idiom (stdlib sqlite3, ``_SCHEMA`` constant,
context-manager protocol) while implementing the procdiag-specific DDL from
design doc §5.2 verbatim.

Key design choices that mirror netdiag:
- WAL mode + synchronous=NORMAL: safe for power loss, avoids per-sample fsyncs
  that would pollute the I/O metrics being measured.
- Buffered writes: ``buffer()`` accumulates rows in memory; ``flush()`` writes
  them in a single transaction (60-second cadence, or on SIGTERM/spike events).
- Incremental rollup: ``rollup_incremental()`` processes only the newly
  completed minutes since the last watermark, so the cost is O(new data) rather
  than O(all data).
- Internal dict cache for registry lookups: ``proc_id_for`` / ``cg_id_for`` are
  called up to once per process per 10-second tick; the cache prevents a
  round-trip SQL query on every call.
"""

from __future__ import annotations

import bisect
import enum
import heapq
import logging
import math
import os
import shutil
import sqlite3
import time
from collections import defaultdict, deque
from contextlib import suppress
from pathlib import Path
from typing import (
    Any,
    Callable,
    Deque,
    Dict,
    Iterable,
    List,
    NamedTuple,
    Optional,
    Tuple,
    Union,
)

from .core import util
from .core.result import Capability, Unobserved
from .core.util import MiB, parse_duration, storable_text

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 10

_Migration = Union[str, Callable[[sqlite3.Connection], None]]


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    """Column names of *table* (empty when the table does not exist)."""
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _add_column(
    table: str, column: str, decl: str
) -> Callable[[sqlite3.Connection], None]:
    """Migration step adding *column* to *table* only when it is missing.

    ``ALTER TABLE … ADD COLUMN`` is not idempotent and SQLite runs DDL outside
    the migration's transaction, so a crash between the ALTER and the version
    bump would otherwise make the next open fail with "duplicate column".
    """

    def step(conn: sqlite3.Connection) -> None:
        if column not in _table_columns(conn, table):
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {decl}")

    return step


def _last_seen_from_rollups(conn: sqlite3.Connection) -> None:
    """Migration step that moves ``last_seen`` up to a program's newest rollup.

    Before schema 9 it stayed at the start of the program's newest process, so
    a server that had run for months would expire as one not seen since.
    """
    for table in ("proc_rollup_1m", "proc_pid_rollup_1m"):
        newest = conn.execute(
            f"SELECT MAX(ts_min), proc_id FROM {table} GROUP BY proc_id"
        )
        conn.executemany(
            "UPDATE proc_registry SET last_seen = ?1 WHERE proc_id = ?2 AND last_seen < ?1",
            [tuple(row) for row in newest],
        )


# The 1-minute process rollup from schema 5 on: one row per minute and process
# (PID), so the workers of one program and the processes before and after a
# restart stay apart.  ``proc_rollup_1m`` keeps the rows rolled up before, one
# per minute and program.
_PROC_PID_ROLLUP_1M = """(
  ts_min REAL, proc_id INTEGER, pid INTEGER,
  cpu_avg REAL, cpu_max REAL,
  rss_avg INTEGER, rss_max INTEGER,
  fds_max INTEGER, threads_max INTEGER,
  rss_file_avg INTEGER,
  PRIMARY KEY (ts_min, proc_id, pid)
)"""


# Forward migrations keyed by the schema version they produce.  Each value is a
# list of idempotent steps (SQL text or a callable taking the connection) that
# upgrade a DB from (version - 1) to version, applied in order on the write
# path by ``_ensure_schema_version``.  ``_SCHEMA`` already contains the
# *current* shape (and is executed before migrating, so new tables already
# exist), so a brand-new DB never runs these — they exist only to bring an
# older on-disk DB forward.
_MIGRATIONS: Dict[int, List[_Migration]] = {
    2: [
        "CREATE INDEX IF NOT EXISTS idx_ops_events_kind_ts ON ops_events(kind, ts)",
    ],
    3: [
        "CREATE TABLE IF NOT EXISTS thermal_samples ("
        " ts REAL PRIMARY KEY, temp_max_c REAL,"
        " cpu_freq_cur_mhz REAL, cpu_freq_max_mhz REAL)",
    ],
    4: [
        _add_column("disk_samples", "inodes_total", "INTEGER"),
        _add_column("disk_samples", "inodes_used", "INTEGER"),
        _add_column("disk_samples", "read_only", "INTEGER"),
        _add_column("proc_registry", "fd_soft_limit", "INTEGER"),
        _add_column("proc_registry", "fd_hard_limit", "INTEGER"),
    ],
    # Only a new table: rows rolled up before stay in proc_rollup_1m as they
    # are.  The version still rises, because an older procdiag would neither
    # read the new table nor roll up into it.
    5: [f"CREATE TABLE IF NOT EXISTS proc_pid_rollup_1m {_PROC_PID_ROLLUP_1M}"],
    # Only a new column each, which SQLite adds without rewriting the table.
    # The version still rises, because an older procdiag would record rows
    # without it.
    6: [_add_column("disk_samples", "avail", "INTEGER")],
    7: [_add_column("disk_samples", "fs_uuid", "TEXT")],
    8: [_add_column("proc_counts", "oom_kills", "INTEGER")],
    # No new shape.  The version rises because a row of the registries now
    # expires by its last_seen, which an older procdiag would leave behind.
    9: [_last_seen_from_rollups],
    10: [
        _add_column("proc_samples", "rss_file", "INTEGER"),
        _add_column("proc_pid_rollup_1m", "rss_file_avg", "INTEGER"),
    ],
}


class ProcIdentity(NamedTuple):
    """A program as ``proc_registry`` knows it.

    ``cmdline`` is the command line of the first process seen, which may
    differ from that of the program's other processes in its digits
    (``--id 2``) and may carry secrets: findings never show it.
    """

    name: str
    cmdline_hash: str
    cmdline: Optional[str]


class StorageVersionError(RuntimeError):
    """Raised when a DB cannot be used because of its schema version.

    Its version is newer than this procdiag supports, or it has none that can be
    read: a SQLite file of other software, or a damaged procdiag DB.
    """


_NOT_PROCDIAG_DB = (
    "procdiag の DB ではありません (スキーマ版が無い、または数として読めません)。"
    "他のソフトの SQLite ファイルか、壊れた DB です。--db に別のパスを指定してください"
)


# Samples kept in memory while the DB cannot be written (disk full, I/O error,
# read-only file): about 14 MiB, or half an hour of a 200-process host.  Older
# ones are dropped, and the loss is recorded as a ``data_lost`` ops_event.
_MAX_UNSAVED_ROWS = 50_000
# Spikes and events kept in the meantime: about 8 hours of the most spikes there are.
_MAX_UNSAVED_EVENTS = 1_000

# How far ``proc_registry.last_seen`` may lag behind a program's newest sample.
_LAST_SEEN_LAG_SEC = 3600.0
# A registry row is kept this long at least, whatever the retention: a recorder
# beside ``procdiag prune`` goes on using the ids of the programs it samples.
_REGISTRY_MIN_AGE_SEC = 86400.0
# Registry columns that change while their row's id is in use.  The next flush
# writes them, so a sighting needs no transaction of its own.
_SET_PROC_LAST_SEEN = "UPDATE proc_registry SET last_seen=? WHERE proc_id=?"
_SET_CG_LAST_SEEN = "UPDATE cgroup_registry SET last_seen=? WHERE cg_id=?"
_SET_PROC_FD_LIMITS = (
    "UPDATE proc_registry SET fd_soft_limit=?, fd_hard_limit=? WHERE proc_id=?"
)


class FileLoss(enum.Enum):
    """How the file of an open DB stopped being the one at its path."""

    MOVED = "moved"  # renamed; the open file is intact and has another name
    DELETED = "deleted"  # or replaced, or moved to another disk; it has no name left
    EMPTIED = "emptied"  # truncated to 0 bytes; what it held is gone


class _Loss(NamedTuple):
    """Samples dropped since the last successful flush."""

    rows: int
    since: float
    until: float

    def detail(self) -> str:
        since, until = (
            time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
            for ts in (self.since, self.until)
        )
        return f"DB に書けなかったため {self.rows} 行を捨てました ({since}〜{until} の記録)"


# ---------------------------------------------------------------------------
# DDL — verbatim from design doc §5.2
# ---------------------------------------------------------------------------

_SCHEMA = f"""
-- メタ情報
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);

-- プロセス台帳
CREATE TABLE IF NOT EXISTS proc_registry (
  proc_id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  cmdline_hash TEXT NOT NULL,
  cmdline_sample TEXT,
  first_seen REAL, last_seen REAL,
  fd_soft_limit INTEGER, fd_hard_limit INTEGER,
  UNIQUE(name, cmdline_hash)
);

-- cgroupユニット台帳
CREATE TABLE IF NOT EXISTS cgroup_registry (
  cg_id INTEGER PRIMARY KEY,
  unit_path TEXT UNIQUE NOT NULL,
  first_seen REAL, last_seen REAL
);

-- Tier1: システムサンプル(1秒)
CREATE TABLE IF NOT EXISTS sys_samples (
  ts REAL PRIMARY KEY,
  cpu_total REAL, cpu_max_core REAL,
  mem_used INTEGER, mem_available INTEGER,
  swap_used INTEGER, swap_in INTEGER, swap_out INTEGER,
  load1 REAL,
  psi_cpu_some10 REAL, psi_mem_some10 REAL, psi_mem_full10 REAL,
  psi_io_some10 REAL, psi_io_full10 REAL,
  disk_read_bytes INTEGER, disk_write_bytes INTEGER,
  self_cpu REAL, self_rss INTEGER
);

-- Tier2a: cgroupサンプル(5秒)
CREATE TABLE IF NOT EXISTS cg_samples (
  ts REAL, cg_id INTEGER,
  cpu_usec_delta INTEGER,
  mem_current INTEGER, mem_swap INTEGER,
  io_rbytes_delta INTEGER, io_wbytes_delta INTEGER,
  pids INTEGER,
  PRIMARY KEY (ts, cg_id)
);

-- Tier2b: プロセスサンプル(10秒)
-- rss_file は rss のうち、読み込んだファイルのページ (/proc/<pid>/status の RssFile)。
-- メモリが足りなければカーネルが捨てられる分。読めないときは NULL
CREATE TABLE IF NOT EXISTS proc_samples (
  ts REAL, proc_id INTEGER, pid INTEGER,
  cpu_pct REAL, rss INTEGER, pss INTEGER,
  num_threads INTEGER, num_fds INTEGER,
  io_read_delta INTEGER, io_write_delta INTEGER,
  rss_file INTEGER,
  PRIMARY KEY (ts, proc_id, pid)
);

-- Tier3: ディスクサンプル
-- avail は root 以外が書き込める空き (df の Avail)。used + avail は、ext4 などが
-- root 用に予約した分だけ total より小さい
-- fs_uuid はマウント元のデバイスのファイルシステムの UUID (/dev/disk/by-uuid)。
-- 分からないときは NULL
CREATE TABLE IF NOT EXISTS disk_samples (
  ts REAL, mountpoint TEXT, total INTEGER, used INTEGER,
  inodes_total INTEGER, inodes_used INTEGER, read_only INTEGER,
  avail INTEGER, fs_uuid TEXT,
  PRIMARY KEY (ts, mountpoint)
);
CREATE TABLE IF NOT EXISTS dir_samples (
  ts REAL, path TEXT, size_bytes INTEGER, is_estimate INTEGER,
  PRIMARY KEY (ts, path)
);
-- サーマル / CPU 周波数 (Tier-3, capability-gated; センサ無し環境では空)
CREATE TABLE IF NOT EXISTS thermal_samples (
  ts REAL PRIMARY KEY,
  temp_max_c REAL, cpu_freq_cur_mhz REAL, cpu_freq_max_mhz REAL
);

-- プロセス数・ゾンビ数 (Tier-2b の走査ごと)
-- oom_kills は走査を始めたときの、起動してからの OOM の強制終了の累計
-- (/proc/vmstat の oom_kill)。読めないときは NULL
CREATE TABLE IF NOT EXISTS proc_counts (
  ts REAL PRIMARY KEY, total INTEGER, zombies INTEGER, oom_kills INTEGER
);
-- systemd サービスの自動再起動 / failed 遷移
CREATE TABLE IF NOT EXISTS service_events (
  ts REAL, unit TEXT, kind TEXT, n_restarts INTEGER, result TEXT
);
-- カーネルログの異常行 (I/O エラー・ハングタスク等)
CREATE TABLE IF NOT EXISTS kernel_events (
  ts REAL, kind TEXT, message TEXT
);
-- 記録セッション (開始・生存・正常停止; 予期しない再起動の検出に使う)
CREATE TABLE IF NOT EXISTS sessions (
  session_id INTEGER PRIMARY KEY,
  started_ts REAL, boot_time REAL, hostname TEXT, procdiag_version TEXT,
  last_alive_ts REAL, stopped_ts REAL
);

-- スパイクイベント
CREATE TABLE IF NOT EXISTS spike_events (
  event_id INTEGER PRIMARY KEY,
  ts REAL, trigger_type TEXT,
  psi_snapshot TEXT,
  top_processes TEXT,
  top_cgroups TEXT
);

-- 欠測・運用イベント
CREATE TABLE IF NOT EXISTS ops_events (
  ts REAL, kind TEXT, detail TEXT
);
-- ops_events は kind での絞り込み(gap/throttle 集計)と ts での retention 削除が
-- 主アクセスだが PK が無く全表走査になる。索引を張って走査を避ける。
CREATE INDEX IF NOT EXISTS idx_ops_events_kind_ts ON ops_events(kind, ts);

-- ロールアップ(1分)
CREATE TABLE IF NOT EXISTS sys_rollup_1m (
  ts_min REAL PRIMARY KEY,
  cpu_avg REAL, cpu_max REAL, cpu_p95 REAL,
  cpu_max_core_max REAL,
  mem_used_avg INTEGER, mem_used_max INTEGER,
  psi_cpu_max REAL, psi_mem_max REAL, psi_io_max REAL,
  swap_out_sum INTEGER
);
CREATE TABLE IF NOT EXISTS proc_rollup_1m (
  ts_min REAL, proc_id INTEGER,
  cpu_avg REAL, cpu_max REAL,
  rss_avg INTEGER, rss_max INTEGER,
  fds_max INTEGER, threads_max INTEGER,
  PRIMARY KEY (ts_min, proc_id)
);
CREATE TABLE IF NOT EXISTS proc_pid_rollup_1m {_PROC_PID_ROLLUP_1M};
CREATE TABLE IF NOT EXISTS cg_rollup_1m (
  ts_min REAL, cg_id INTEGER,
  cpu_usec_sum INTEGER,
  mem_avg INTEGER, mem_max INTEGER,
  io_rbytes_sum INTEGER, io_wbytes_sum INTEGER,
  PRIMARY KEY (ts_min, cg_id)
);
"""

# ---------------------------------------------------------------------------
# TABLE_COLUMNS — column-name lists that define SampleBatch.rows tuple order
# ---------------------------------------------------------------------------

TABLE_COLUMNS: Dict[str, List[str]] = {
    "sys_samples": [
        "ts",
        "cpu_total",
        "cpu_max_core",
        "mem_used",
        "mem_available",
        "swap_used",
        "swap_in",
        "swap_out",
        "load1",
        "psi_cpu_some10",
        "psi_mem_some10",
        "psi_mem_full10",
        "psi_io_some10",
        "psi_io_full10",
        "disk_read_bytes",
        "disk_write_bytes",
        "self_cpu",
        "self_rss",
    ],
    "cg_samples": [
        "ts",
        "cg_id",
        "cpu_usec_delta",
        "mem_current",
        "mem_swap",
        "io_rbytes_delta",
        "io_wbytes_delta",
        "pids",
    ],
    "proc_samples": [
        "ts",
        "proc_id",
        "pid",
        "cpu_pct",
        "rss",
        "pss",
        "num_threads",
        "num_fds",
        "io_read_delta",
        "io_write_delta",
        "rss_file",
    ],
    "disk_samples": [
        "ts",
        "mountpoint",
        "total",
        "used",
        "inodes_total",
        "inodes_used",
        "read_only",
        "avail",
        "fs_uuid",
    ],
    "dir_samples": [
        "ts",
        "path",
        "size_bytes",
        "is_estimate",
    ],
    "thermal_samples": [
        "ts",
        "temp_max_c",
        "cpu_freq_cur_mhz",
        "cpu_freq_max_mhz",
    ],
    "proc_counts": ["ts", "total", "zombies", "oom_kills"],
    "service_events": ["ts", "unit", "kind", "n_restarts", "result"],
    "kernel_events": ["ts", "kind", "message"],
    # A sampler's read position, committed in the same flush as its rows.
    "meta": ["key", "value"],
    "sys_rollup_1m": [
        "ts_min",
        "cpu_avg",
        "cpu_max",
        "cpu_p95",
        "cpu_max_core_max",
        "mem_used_avg",
        "mem_used_max",
        "psi_cpu_max",
        "psi_mem_max",
        "psi_io_max",
        "swap_out_sum",
    ],
    "proc_rollup_1m": [
        "ts_min",
        "proc_id",
        "cpu_avg",
        "cpu_max",
        "rss_avg",
        "rss_max",
        "fds_max",
        "threads_max",
    ],
    "proc_pid_rollup_1m": [
        "ts_min",
        "proc_id",
        "pid",
        "cpu_avg",
        "cpu_max",
        "rss_avg",
        "rss_max",
        "fds_max",
        "threads_max",
        "rss_file_avg",
    ],
    "cg_rollup_1m": [
        "ts_min",
        "cg_id",
        "cpu_usec_sum",
        "mem_avg",
        "mem_max",
        "io_rbytes_sum",
        "io_wbytes_sum",
    ],
}

_COLUMN_SETS: Dict[str, frozenset] = {t: frozenset(c) for t, c in TABLE_COLUMNS.items()}


def make_row(table: str, **values: Any) -> tuple:
    """Build a positional ``SampleBatch`` row for *table* from named columns.

    Samplers name every column instead of hand-ordering a tuple, so adding or
    reordering a column in ``TABLE_COLUMNS`` can never silently shift values
    into the wrong column: a missing or unknown name raises immediately.
    """
    cols = TABLE_COLUMNS[table]
    if values.keys() != _COLUMN_SETS[table]:
        missing = [c for c in cols if c not in values]
        unknown = [k for k in values if k not in _COLUMN_SETS[table]]
        raise ValueError(
            f"{table}: 列が一致しません (不足: {missing}, 不明: {unknown})"
        )
    return tuple(values[c] for c in cols)


# Up to this length ``missing_io_ratio`` goes process by process.
_SHORT_RANGE_SEC = 3600.0


# ---------------------------------------------------------------------------
# Table groups — one place that knows which tables share which policy
# ---------------------------------------------------------------------------

# Raw high-frequency samples: kept for ``retention.raw`` (e.g. 48h).
RAW_TABLES = ("sys_samples", "cg_samples", "proc_samples", "proc_counts")
# 1-minute rollups: keyed by ``ts_min`` and kept for ``retention.rollup``.
_ROLLUP_TABLES = (
    "sys_rollup_1m",
    "proc_rollup_1m",
    "proc_pid_rollup_1m",
    "cg_rollup_1m",
)
# Low-frequency raw samples that are cheap enough to keep as long as rollups.
_LONG_LIVED_TABLES = (
    "disk_samples",
    "dir_samples",
    "thermal_samples",
    "service_events",
    "kernel_events",
    "spike_events",
)
# Samplers that legitimately never write on some hosts (no thermal sensor, no
# watch_dirs configured).
OPTIONAL_SAMPLER_TABLES = frozenset({"thermal_samples", "dir_samples"})
# What procdiag 0.3 and older (recordings without sessions) never recorded.
_BEFORE_SESSIONS = (Capability.KERNEL_LOG, Capability.SYSTEMD, Capability.SESSIONS)
_BEFORE_SESSIONS_REASON = (
    "0.3 以前の procdiag で記録した期間です。この版はカーネルログ・サービスの再起動・"
    "記録の開始と停止・inode・読み取り専用マウントを記録していません"
)
# Tables without a ``ts`` column (lookups, and the tiny session history that is
# kept for good so reboots can be compared across the whole recording).
_NO_TS_TABLES = ("meta", "proc_registry", "cgroup_registry", "sessions")
# Every table, in the order ``counts()`` reports them.
_ALL_TABLES = (
    *_NO_TS_TABLES,
    *RAW_TABLES,
    *_LONG_LIVED_TABLES,
    "ops_events",
    *_ROLLUP_TABLES,
)


def _ts_column(table: str) -> Optional[str]:
    """Return the timestamp column of *table* (``None`` for lookup tables)."""
    if table in _NO_TS_TABLES:
        return None
    return "ts_min" if table in _ROLLUP_TABLES else "ts"


# No row can have been recorded later than now; a few minutes of slack keep a
# DB read on a host whose clock is slightly behind the recorder's whole.
_CLOCK_AHEAD_SLACK_SECONDS = 300.0


def _clock_horizon() -> float:
    """Rows stamped at or after this were written while the clock ran ahead."""
    return time.time() + _CLOCK_AHEAD_SLACK_SECONDS


# Headroom on the guard's post-VACUUM size estimate (see _size_after_vacuum).
_VACUUM_ESTIMATE_MARGIN = 1.05
# How far the pages in use can sit above what a VACUUM leaves (measured: 5% to
# 33%): the least a VACUUM can leave when SQLite cannot report dbstat.
_IN_USE_MAX_OVERSTATEMENT = 1.33

# Share of the file the guard keeps reusable when it cannot VACUUM, so that
# recording fills freed pages instead of extending the file.
_GUARD_HOLD_SLACK = 0.05

# Rungs of the DB size guard: (name, raw retention, rollup retention).  A
# ``None`` rollup leaves the configured rollup retention alone, so only the last
# two rungs ever shorten it.
_GUARD_LADDER: Tuple[Tuple[str, str, Optional[str]], ...] = (
    ("raw_24h", "24h", None),
    ("raw_12h", "12h", None),
    ("raw_6h", "6h", None),
    ("rollup_30d", "6h", "30d"),
    ("rollup_14d", "6h", "14d"),
)


_WAL_SUFFIXES = ("-wal", "-shm")


def wal_files_exist(path: Path) -> bool:
    """Whether a ``-wal`` or ``-shm`` file lies beside the DB at *path*."""
    path = path.resolve()
    return any(os.path.exists(f"{path}{suffix}") for suffix in _WAL_SUFFIXES)


def wal_holds_data(path: Path) -> bool:
    """Whether the DB at *path* alone lacks the newest records: they are in ``-wal``."""
    try:
        return os.stat(f"{path.resolve()}-wal").st_size > 0
    except FileNotFoundError:
        return False


def drop_idle_wal_files(path: Path) -> None:
    """Remove the ``-wal`` / ``-shm`` that opening *path* read-only created.

    SQLite deletes both when the last connection to a WAL database closes, but a
    connection that can only read cannot, so every read left a pair that looks
    like a recording still running.  Opening the DB for writing and closing it
    lets SQLite do the deleting, and it leaves the files alone while a recorder
    has the DB open.  Call it only when the files did not exist before the read:
    a ``-wal`` that holds data is the recording's and is never touched.

    The exclusive lock makes it work on a full disk too, where the ``-shm`` an
    ordinary connection needs cannot be written.  SQLite then deletes only the
    ``-wal``.  While the lock is held nobody else has the DB open, which is when
    SQLite itself deletes a ``-shm``.
    """
    path = path.resolve()
    try:
        conn = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)
    except sqlite3.Error:
        return
    try:
        conn.execute("PRAGMA locking_mode=EXCLUSIVE")
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        if not wal_holds_data(path):
            with suppress(OSError):
                os.unlink(f"{path}-shm")
    except sqlite3.Error:
        pass
    finally:
        conn.close()


def _stored_version(conn: sqlite3.Connection) -> Optional[int]:
    """The schema version of the DB *conn* is open on, ``None`` if it has no tables yet.

    Raises :class:`StorageVersionError` for a file that has tables but no readable
    version.  procdiag stamps the version in the transaction that creates the
    tables, so such a file is not one of its own, and nothing must be written to it.
    """
    if (
        conn.execute("SELECT 1 FROM sqlite_master WHERE type='table'").fetchone()
        is None
    ):
        return None
    try:
        row = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
    except sqlite3.OperationalError as exc:
        if "no such" not in str(exc):
            raise  # busy or failing, not foreign
        row = None
    try:
        return int(row[0])
    except (TypeError, ValueError):
        raise StorageVersionError(_NOT_PROCDIAG_DB) from None


# What SQLite says when it cannot make the ``-shm`` file: no permission or a
# read-only mount, a full disk, no inode left.
_NO_SHM_ERRORS = ("readonly", "disk I/O error", "unable to open")


def connect_read_only(path: Path) -> sqlite3.Connection:
    """Open the DB at *path* read-only, also where no file can be created beside it.

    Reading a WAL database with ``mode=ro`` still creates a ``-shm`` file beside
    it, which fails when the reader cannot write that directory (a recording made
    by root, a read-only mount) or the disk is full.  With no ``-wal`` data
    waiting, no recorder has the file open, so ``immutable=1`` reads the main file
    as it is.  A ``-wal`` that still holds data is never skipped, because that
    would silently drop the latest samples.
    """
    uri = path.resolve().as_uri()
    conn = sqlite3.connect(uri + "?mode=ro", uri=True)
    try:
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
        return conn
    except sqlite3.DatabaseError as exc:
        conn.close()
        if wal_holds_data(path) or not any(e in str(exc) for e in _NO_SHM_ERRORS):
            raise
    return sqlite3.connect(uri + "?mode=ro&immutable=1", uri=True)


def _no_room_to_sort(path: Path) -> bool:
    """Whether the temporary files of a large sort may not fit on their disk.

    That is often the full disk the DB at *path* was recorded on.  Sorting in
    memory instead is for that case only: 16 million process samples (48 hours of
    950 processes, a DB of about 1.3 GB) took 770 MB of memory, or a temporary
    file of less than 150 MB.
    """
    # The folders SQLite tries, in its order.
    given = (os.environ.get("SQLITE_TMPDIR"), os.environ.get("TMPDIR"))
    for folder in (*given, "/var/tmp", "/usr/tmp", "/tmp", "."):
        if folder and os.path.isdir(folder) and os.access(folder, os.W_OK | os.X_OK):
            return shutil.disk_usage(folder).free < path.stat().st_size / 4
    return True


# ---------------------------------------------------------------------------
# Storage class
# ---------------------------------------------------------------------------


def _identity(st: os.stat_result) -> Tuple[int, int]:
    return st.st_dev, st.st_ino


def _open_files() -> Dict[Tuple[int, int], os.stat_result]:
    """The files this process has open.

    Opening the DB once more to look at it is no option: closing any descriptor
    of a file drops the locks SQLite holds on it.
    """
    files = {}
    for fd in os.listdir("/proc/self/fd"):
        try:
            st = os.stat(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        files[_identity(st)] = st
    return files


class Storage:
    """SQLite backend for procdiag.

    ``recorder.py`` (T05) owns the write path; ``diagnosis/engine.py`` (T06)
    and ``report.py`` (T07) use the read path.  Opening with
    ``read_only=True`` enforces that separation at the OS level.
    """

    def __init__(self, path: Any, *, read_only: bool = False) -> None:
        self.path = Path(path)
        self._read_only = read_only

        # Files a read-only open leaves are removed again on close; files that
        # were there already belong to a recording (see drop_idle_wal_files).
        self._drop_wal_files = read_only and not wal_files_exist(self.path)
        if read_only:
            self.conn = connect_read_only(self.path)
        else:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # A Recorder opens its DB where it is built and may write from the
            # thread that runs it; it never uses the connection from two at once.
            self.conn = sqlite3.connect(str(self.path), check_same_thread=False)

        self.conn.row_factory = sqlite3.Row
        try:
            self._prepare(read_only)
        except BaseException:
            # e.g. StorageVersionError: do not leak the connection to the caller.
            self.conn.close()
            if self._drop_wal_files:
                drop_idle_wal_files(self.path)
            raise
        self._file = None if read_only else _identity(self.path.stat())

        # In-memory write buffer: table_name -> list[tuple]
        self._buffer: Dict[str, List[tuple]] = defaultdict(list)

        # Registry updates for the next flush: statement -> {row id: values}.
        self._registry_updates: Dict[str, Dict[int, tuple]] = defaultdict(dict)
        self._lost: Optional[_Loss] = None
        # Rows _commit could not write: (statement, values).
        self._unsaved_events: Deque[Tuple[str, tuple]] = deque(
            maxlen=_MAX_UNSAVED_EVENTS
        )
        self._last_event_before_session = 0

        # Query result cache, enabled only for read-only sessions so multiple
        # rules over the same window share a single scan.  ``None`` disables it
        # on the writable recorder connection (its data changes per tick).
        self._rows_cache: Optional[Dict[tuple, List[sqlite3.Row]]] = (
            {} if read_only else None
        )
        self._proc_columns_cache: Optional[Dict[tuple, Dict]] = (
            {} if read_only else None
        )

    def file_loss(self) -> Optional[FileLoss]:
        """Whether the DB at ``path`` is no longer the one this connection writes.

        SQLite does not say: it goes on writing to a file that has no name any
        more.  ``None`` also when the path cannot be looked up for another
        reason (a network mount that does not answer).
        """
        if self._file is None:
            return None
        try:
            st = self.path.stat()
            if _identity(st) == self._file:
                # Never empty once it was opened for writing.
                return None if st.st_size else FileLoss.EMPTIED
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            return None
        opened = _open_files().get(self._file)
        if opened and opened.st_nlink:
            return FileLoss.MOVED
        # A checkpoint would move the rows from the -wal, all that will be left
        # (see ``close``), into a file that is gone.
        with suppress(sqlite3.Error):
            self.conn.execute("PRAGMA wal_autocheckpoint=0")
        return FileLoss.DELETED

    # ------------------------------------------------------------------
    # Schema versioning / migrations
    # ------------------------------------------------------------------

    def _prepare(self, read_only: bool) -> None:
        """Set pragmas and bring the schema up to date (write) or check it (read)."""
        if read_only:
            # A read-only connection cannot switch the journal mode (it raises
            # on a DB that is not already WAL, e.g. a copy made by another
            # tool); a WAL DB is read in WAL mode regardless.
            self.conn.execute("PRAGMA synchronous=NORMAL")
            if _no_room_to_sort(self.path):
                self.conn.execute("PRAGMA temp_store=MEMORY")
            self._check_read_only_version()
            return

        # Before the pragma below: it would rewrite the header of a foreign file.
        _stored_version(self.conn)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        # One transaction with the version stamp, so that a kill in between
        # cannot leave an older version with a newer version's tables.
        self.conn.executescript("BEGIN;" + _SCHEMA)
        self._ensure_schema_version()
        self.conn.commit()

    def _ensure_schema_version(self) -> None:
        """Read the stored schema version and migrate forward if needed.

        Write path only.  A brand-new DB (no stored version) is stamped with the
        current version.  An older DB has each pending migration in
        ``_MIGRATIONS`` applied in order.  A DB written by a *newer* procdiag is
        refused outright so a future schema is never silently mis-read.
        """
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()
        if row is None:
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            self.conn.commit()
            return

        stored = int(row["value"])
        if stored == SCHEMA_VERSION:
            return
        if stored > SCHEMA_VERSION:
            raise StorageVersionError(
                f"DB のスキーマ版 {stored} はこの procdiag (版 {SCHEMA_VERSION}) "
                "より新しいため開けません。procdiag を更新してください。"
            )

        for target in range(stored + 1, SCHEMA_VERSION + 1):
            for step in _MIGRATIONS.get(target, []):
                if callable(step):
                    step(self.conn)
                else:
                    self.conn.execute(step)
            self.conn.execute(
                "UPDATE meta SET value=? WHERE key='schema_version'",
                (str(target),),
            )
        self.conn.commit()
        logger.info("スキーマを版 %d から %d へ移行しました", stored, SCHEMA_VERSION)

    def _check_read_only_version(self) -> None:
        """Refuse a read-only DB written by a *newer* procdiag.

        Older DBs are tolerated silently: a read-only connection cannot migrate,
        and past migrations only add tables, indexes and columns that reads
        survive without.
        """
        version = _stored_version(self.conn)
        if version is not None and version > SCHEMA_VERSION:
            raise StorageVersionError(
                f"DB のスキーマ版 {version} はこの procdiag "
                f"(版 {SCHEMA_VERSION}) より新しいため読めません。"
            )

    # ------------------------------------------------------------------
    # Write path (recorder-only)
    # ------------------------------------------------------------------

    def buffer(self, table: str, rows: List[tuple]) -> None:
        """Accumulate rows in the in-memory buffer for a later flush.

        Each row is INSERTed positionally in ``TABLE_COLUMNS[table]`` order, so a
        row whose width drifted from that map would silently shift columns or
        raise a cryptic SQLite error at flush.  Reject the mismatch here with a
        clear, table-named message instead (issue v0.3 §2-6); combined with
        ``test_table_columns_match_schema`` (§2-2) this fences the write path
        against schema/sampler drift.  Text is stored as :func:`storable_text`.
        """
        cols = TABLE_COLUMNS.get(table)
        if cols is not None:
            width = len(cols)
            for row in rows:
                if len(row) != width:
                    raise ValueError(
                        f"{table}: 行の列数 {len(row)} が TABLE_COLUMNS の "
                        f"{width} 列と一致しません"
                    )
        self._buffer[table].extend(_storable_row(row) for row in rows)

    def flush(self, *, reason: str = "interval") -> int:
        """Write all buffered rows to SQLite in a single transaction.

        Returns the total number of rows written.  When ``reason`` is
        ``"spike"`` or ``"signal"`` an ops_event is also recorded so
        operators can see why a flush happened mid-interval.

        When the write fails the rows stay buffered for the next flush, up to
        ``_MAX_UNSAVED_ROWS`` samples; the oldest beyond that are dropped, and
        the next successful flush records how many as a ``data_lost`` event.
        """
        if not (self._buffer or self._registry_updates or self._unsaved_events):
            if reason in ("spike", "signal"):
                self.record_event(reason, "バッファ空でフラッシュ")
            return 0

        total = 0
        try:
            with self.conn:
                for table, rows in self._buffer.items():
                    if not rows:
                        continue
                    cols = TABLE_COLUMNS.get(table)
                    if cols is None:
                        continue  # unknown table — silently skip
                    placeholders = ", ".join("?" * len(cols))
                    col_list = ", ".join(cols)
                    self.conn.executemany(
                        f"INSERT OR REPLACE INTO {table} ({col_list}) VALUES ({placeholders})",
                        rows,
                    )
                    total += len(rows)
                for sql, values in self._registry_updates.items():
                    self.conn.executemany(
                        sql, [(*row, row_id) for row_id, row in values.items()]
                    )
                if self._lost is not None:
                    self._insert_event("data_lost", self._lost.detail())
                if reason in ("spike", "signal"):
                    self._insert_event("flush", f"reason={reason}")
        except Exception:
            self._drop_oldest_unsaved()
            raise
        self._buffer.clear()
        self._registry_updates.clear()
        self._lost = None
        self._write_unsaved_events()
        return total

    def _write_unsaved_events(self) -> None:
        """Write the events kept by :meth:`_commit`, now that the samples are in.

        Apart from the samples, and a table at a time: one that is damaged must not
        hold back the rest.
        """
        for statement in {sql for sql, _ in self._unsaved_events}:
            rows = [values for sql, values in self._unsaved_events if sql == statement]
            try:
                with self.conn:
                    self.conn.executemany(statement, rows)
            except sqlite3.Error as exc:
                logger.error(
                    "スパイク・出来事 %d 件を記録 DB に書き込めません: %s",
                    len(rows),
                    exc,
                )
                continue
            for values in rows:
                self._unsaved_events.remove((statement, values))

    def _drop_oldest_unsaved(self) -> None:
        """Drop the oldest buffered samples beyond ``_MAX_UNSAVED_ROWS``.

        Whole ticks go (every row of a timestamp), so no tick keeps only some of
        its processes.  ``meta`` rows are keyed settings, not timed samples.
        """
        samples = [rows for table, rows in self._buffer.items() if table != "meta"]
        excess = sum(map(len, samples)) - _MAX_UNSAVED_ROWS
        if excess <= 0:
            return
        oldest = heapq.nsmallest(excess, (row[0] for rows in samples for row in rows))
        dropped = 0
        for rows in samples:
            kept = [row for row in rows if row[0] > oldest[-1]]
            dropped += len(rows) - len(kept)
            rows[:] = kept
        lost = self._lost or _Loss(0, oldest[0], oldest[0])
        self._lost = _Loss(lost.rows + dropped, lost.since, oldest[-1])
        logger.warning(
            "記録 DB に書けないため、古い記録 %d 行を捨てました "
            "(書けるまでメモリに残すのは %d 行まで)",
            dropped,
            _MAX_UNSAVED_ROWS,
        )

    def rollup_incremental(self) -> None:
        """Aggregate completed minutes into rollup tables since last watermark.

        Only minutes whose end timestamp is strictly in the past are processed
        so we never aggregate an in-progress minute.  The watermark stored in
        ``meta`` advances after each successful batch, making this idempotent
        and safe to call frequently.
        """
        now = time.time()
        current_minute_floor = int(now / 60) * 60  # start of the current minute

        wm_row = self.conn.execute(
            "SELECT value FROM meta WHERE key='rollup_watermark'"
        ).fetchone()
        watermark = float(wm_row["value"]) if wm_row else 0.0

        if watermark > current_minute_floor:
            # Wall clock moved backward (NTP step / suspend / manual set) since
            # the watermark was written: it now sits in the "future", so the
            # normal `>= floor` guard below would skip every rolled-back minute
            # forever.  Reset the watermark to now and surface the event so the
            # observer can flag the affected window.
            with self.conn:
                self._insert_event(
                    "clock_skew",
                    f"rollup watermark {watermark:.0f} > 現在分 {current_minute_floor}"
                    " — 時計巻き戻しを検出し watermark を補正",
                )
                self.set_meta("rollup_watermark", str(current_minute_floor))
            return

        if watermark >= current_minute_floor:
            return  # nothing to roll up yet (only an in-progress minute)

        # --- sys_rollup_1m ---
        sys_rows = self.conn.execute(
            "SELECT ts, cpu_total, cpu_max_core, mem_used, "
            "       psi_cpu_some10, psi_mem_some10, psi_io_some10, swap_out "
            "FROM sys_samples "
            "WHERE ts >= ? AND ts < ? "
            "ORDER BY ts",
            (watermark, current_minute_floor),
        ).fetchall()

        minute_buckets: Dict[float, List[sqlite3.Row]] = defaultdict(list)
        for row in sys_rows:
            minute_buckets[_minute(row["ts"])].append(row)

        # sys_rollup_1m needs a p95, which SQLite cannot aggregate, so this
        # one table is rolled up in Python (it is 1 row/s — small).
        for bucket, rows in minute_buckets.items():
            cpu_vals = _non_null(rows, "cpu_total")
            mem_vals = _non_null(rows, "mem_used")
            swap_out = _non_null(rows, "swap_out")
            mem_avg = _avg(mem_vals)
            self.conn.execute(
                "INSERT OR REPLACE INTO sys_rollup_1m "
                "(ts_min, cpu_avg, cpu_max, cpu_p95, cpu_max_core_max, "
                " mem_used_avg, mem_used_max, psi_cpu_max, psi_mem_max, "
                " psi_io_max, swap_out_sum) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    bucket,
                    _avg(cpu_vals),
                    _max(cpu_vals),
                    _p95(cpu_vals),
                    _max(_non_null(rows, "cpu_max_core")),
                    int(mem_avg) if mem_avg is not None else None,
                    _max(mem_vals),
                    _max(_non_null(rows, "psi_cpu_some10")),
                    _max(_non_null(rows, "psi_mem_some10")),
                    _max(_non_null(rows, "psi_io_some10")),
                    sum(swap_out) if swap_out else None,
                ),
            )

        # --- proc_pid_rollup_1m (SQL aggregation) ---
        # proc_samples is the dominant volume (processes × ticks); aggregate it
        # in SQLite (AVG/MAX) rather than pulling every row into Python.  No
        # percentile column here, so a single INSERT…SELECT…GROUP BY suffices.
        # AVG/MAX give NULL for a group whose values are all NULL.
        self.conn.execute(
            "INSERT OR REPLACE INTO proc_pid_rollup_1m "
            "(ts_min, proc_id, pid, cpu_avg, cpu_max, rss_avg, rss_max, "
            " fds_max, threads_max, rss_file_avg) "
            "SELECT CAST(ts / 60 AS INTEGER) * 60.0 AS ts_min, proc_id, pid, "
            "       AVG(cpu_pct), MAX(cpu_pct), "
            "       CAST(AVG(rss) AS INTEGER), MAX(rss), "
            "       MAX(num_fds), MAX(num_threads), CAST(AVG(rss_file) AS INTEGER) "
            "FROM proc_samples "
            "WHERE ts >= ? AND ts < ? "
            "GROUP BY ts_min, proc_id, pid",
            (watermark, current_minute_floor),
        )

        newest = self.conn.execute(
            "SELECT MAX(ts), proc_id FROM proc_samples WHERE ts >= ? AND ts < ? "
            "GROUP BY proc_id",
            (watermark, current_minute_floor),
        ).fetchall()
        self.conn.executemany(
            "UPDATE proc_registry SET last_seen = ?1 WHERE proc_id = ?2"
            f" AND last_seen < ?1 - {_LAST_SEEN_LAG_SEC}",
            [tuple(row) for row in newest],
        )

        # --- cg_rollup_1m (SQL aggregation) ---
        # SQL SUM of an all-NULL group is NULL, not 0.
        self.conn.execute(
            "INSERT OR REPLACE INTO cg_rollup_1m "
            "(ts_min, cg_id, cpu_usec_sum, mem_avg, mem_max, "
            " io_rbytes_sum, io_wbytes_sum) "
            "SELECT CAST(ts / 60 AS INTEGER) * 60.0 AS ts_min, cg_id, "
            "       COALESCE(SUM(cpu_usec_delta), 0), "
            "       CAST(AVG(mem_current) AS INTEGER), MAX(mem_current), "
            "       COALESCE(SUM(io_rbytes_delta), 0), "
            "       COALESCE(SUM(io_wbytes_delta), 0) "
            "FROM cg_samples "
            "WHERE ts >= ? AND ts < ? "
            "GROUP BY ts_min, cg_id",
            (watermark, current_minute_floor),
        )

        # Advance watermark
        self.set_meta("rollup_watermark", str(current_minute_floor))
        self.conn.commit()

    def retention(
        self, raw: str = "48h", rollup: Optional[str] = "90d"
    ) -> Dict[str, int]:
        """Delete expired rows from raw-sample and rollup tables.

        ``raw`` and ``rollup`` are duration strings accepted by
        :func:`~procdiag.core.util.parse_duration` (e.g. ``"48h"``, ``"90d"``).
        ``rollup=None`` leaves the rollup tables alone.  Both are parsed before
        the first delete, so a bad duration deletes nothing.
        Returns ``{"raw_deleted": n, "rollup_deleted": m}``.
        """
        cutoffs = self._expiry_cutoffs(raw, rollup)
        with self.conn:
            return self._delete_expired(*cutoffs)

    def _expiry_cutoff(self, keep: str) -> float:
        """The timestamp before which rows kept for *keep* expire.

        By the wall clock only when it is known to be right.  A clock that runs
        ahead (an RTC in local time or without a battery, before NTP answers)
        makes every row look old, and so does a host that was switched off for
        long.  Until they can be told apart the recorded minutes count: no more
        of them can have been recorded than have passed.
        """
        # Asked first: a clock set right in between must not vouch for the
        # time read before.
        synchronized = util.clock_synchronized()
        now = time.time()
        seconds = parse_duration(keep)
        if synchronized:
            return now - seconds
        row = self.conn.execute(
            "SELECT CAST(ts / 60 AS INTEGER) * 60.0 AS minute FROM sys_samples"
            " WHERE ts <= :now"
            " UNION SELECT ts_min FROM sys_rollup_1m WHERE ts_min <= :now"
            " ORDER BY minute DESC LIMIT 1 OFFSET :minutes",
            {"now": now, "minutes": math.ceil(seconds / 60)},
        ).fetchone()
        return -math.inf if row is None else min(row["minute"], now - seconds)

    def _expiry_cutoffs(
        self, raw: str, rollup: Optional[str]
    ) -> Tuple[float, Optional[float]]:
        """The cutoffs of raw and rollup rows (``None``: keep all)."""
        return self._expiry_cutoff(raw), (
            None if rollup is None else self._expiry_cutoff(rollup)
        )

    def _delete_expired(
        self, raw_cutoff: float, rollup_cutoff: Optional[float]
    ) -> Dict[str, int]:
        """Delete rows older than the cutoffs, in the caller's transaction."""
        raw_deleted = self._delete_before(RAW_TABLES, raw_cutoff)
        rollup_deleted = 0
        if rollup_cutoff is not None:
            self._forget_unseen(min(raw_cutoff, rollup_cutoff))
            rollup_deleted = self._delete_before(
                _ROLLUP_TABLES + _LONG_LIVED_TABLES, rollup_cutoff
            )
        return {"raw_deleted": raw_deleted, "rollup_deleted": rollup_deleted}

    def _forget_unseen(self, cutoff: float) -> None:
        """Delete the programs and units with no row left after the cutoff.

        Programs of the newest scan stay even when their ``last_seen`` is old:
        after a long suspend the recorder has not had a minute to move it up.
        """
        cutoff = min(cutoff, time.time() - _REGISTRY_MIN_AGE_SEC) - _LAST_SEEN_LAG_SEC
        self.conn.execute(
            "DELETE FROM proc_registry WHERE last_seen < ? AND proc_id NOT IN"
            " (SELECT proc_id FROM proc_samples"
            "  WHERE ts = (SELECT MAX(ts) FROM proc_samples))",
            (cutoff,),
        )
        self.conn.execute("DELETE FROM cgroup_registry WHERE last_seen < ?", (cutoff,))

    def _delete_before(self, tables: Iterable[str], cutoff: float) -> int:
        """Delete rows older than *cutoff* from *tables*; return the row count."""
        deleted = 0
        for tbl in tables:
            cur = self.conn.execute(
                f"DELETE FROM {tbl} WHERE {_ts_column(tbl)} < ?", (cutoff,)
            )
            deleted += cur.rowcount
        return deleted

    def _wal_bytes(self) -> int:
        try:
            return Path(str(self.path) + "-wal").stat().st_size
        except OSError:
            return 0

    def _disk_bytes(self) -> int:
        """Bytes the DB occupies on disk: the main file plus its ``-wal``."""
        try:
            main = self.path.stat().st_size
        except OSError:
            main = 0
        return main + self._wal_bytes()

    def _size_after_vacuum(self) -> int:
        """Estimate the file size after a VACUUM: what the guard steers by.

        DELETE only moves pages to the freelist and leaves the rest half
        empty, so the file keeps its size until a VACUUM and the pages in use
        overstate the result (measured: 5% to 33% too high).  The bytes the
        b-trees actually use (``dbstat``), each b-tree rounded up to whole
        pages as the VACUUM writes it, land 0.3% to 3.2% below the result on
        DBs of 1 to 14 MB and cost a read of the file, with no extra disk
        space and no rewrite.  The estimate adds a margin of 5% to that, which
        puts it 1.7% to 4.6% above the result there, and falls back to the pages in
        use when SQLite lacks ``dbstat``.  It is not a bound: on tables whose
        rows nearly fill a page, or whose deletions are scattered, a VACUUM
        leaves more than 1.5 times what it says (measured: 64% to 104% of the
        result across such tables).
        """
        return self._vacuum_size_bounds()[1]

    def _vacuum_size_bounds(self) -> Tuple[int, int]:
        """``(least, likely)``: the least a VACUUM can leave, and the estimate.

        *least* is the b-trees' bytes rounded up to pages, without the margin
        (the pages in use over their largest overstatement when ``dbstat`` is
        missing); a VACUUM left at least that much in every measurement.
        """
        page_count = self.conn.execute("PRAGMA page_count").fetchone()[0]
        free_pages = self.conn.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = self.conn.execute("PRAGMA page_size").fetchone()[0]
        in_use = (page_count - free_pages) * page_size
        try:
            per_tree = self.conn.execute(
                "SELECT SUM(pgsize - unused) FROM dbstat GROUP BY name"
            ).fetchall()
        except sqlite3.Error:
            return int(in_use / _IN_USE_MAX_OVERSTATEMENT), in_use
        used = sum(-(-(used or 0) // page_size) * page_size for (used,) in per_tree)
        return min(in_use, used), min(in_use, int(used * _VACUUM_ESTIMATE_MARGIN))

    def _truncate_wal(self, *, wait: bool = True) -> Optional[str]:
        """Checkpoint and truncate the ``-wal``; None when done, else why not.

        ``"reader"`` when a reader blocks it, otherwise the error's text.  A
        reader makes the checkpoint wait for SQLite's busy timeout (5 s);
        ``wait=False`` gives up at once, for the hourly check that runs on the
        sampling thread and must not stall it.
        """
        timeout = None
        try:
            if not wait:
                timeout = self.conn.execute("PRAGMA busy_timeout").fetchone()[0]
                self.conn.execute("PRAGMA busy_timeout=0")
            busy = self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        except sqlite3.Error as exc:
            logger.warning("DBサイズガード: WAL の切り詰め失敗: %s", exc)
            return str(exc)
        finally:
            if timeout is not None:
                try:
                    self.conn.execute(f"PRAGMA busy_timeout={int(timeout)}")
                except sqlite3.Error:
                    pass
        return "reader" if busy else None

    def _guard_event(self, kind: str, detail: str) -> None:
        """Record a guard event; a full disk must not abort the guard."""
        try:
            self.record_event(kind, detail)
        except sqlite3.Error as exc:
            logger.warning("DBサイズガード: イベント記録失敗 (%s): %s", kind, exc)

    def _free_bytes(self) -> int:
        try:
            return shutil.disk_usage(self.path.parent).free
        except OSError:
            return 0

    def _vacuum(self, result_size: int) -> bool:
        """VACUUM when the disk can hold its copy; True when it ran.

        In WAL mode a VACUUM builds the rebuilt DB in a temp file and then
        writes all of it into the ``-wal``, so it needs about twice the
        *result_size* free (measured: the peak was twice the result).  Without
        that room it is skipped: the deleted rows' pages stay on the freelist
        and later writes reuse them, so the file stops growing, and the next
        hourly run tries again.
        """
        needed = 2 * result_size
        free = self._free_bytes()
        if free < needed:
            logger.warning(
                "DBサイズガード: VACUUM を見送り (空き %d MB < 必要 %d MB)",
                free // MiB,
                needed // MiB,
            )
            self._guard_event(
                "db_guard_error",
                f"VACUUM を見送り: 空き {free // MiB}MB < 必要 {needed // MiB}MB",
            )
            return False
        try:
            self.conn.execute("VACUUM")
        except (sqlite3.Error, OSError) as exc:
            logger.warning("DBサイズガード: VACUUM 失敗: %s", exc)
            self._guard_event("db_guard_error", f"VACUUM 失敗: {exc}")
            return False
        return True

    def enforce_size_budget(
        self,
        *,
        max_bytes: Optional[int],
        min_free_bytes: Optional[int],
    ) -> Dict[str, Any]:
        """Enforce DB size and free-disk constraints with a deterministic ladder.

        Checks the current DB size (main file + WAL) and available disk space.
        If either limit is exceeded the method shortens retention one rung of
        ``_GUARD_LADDER`` at a time and stops at the first rung whose result
        fits.  A rung is judged by the size the file will have after a VACUUM
        (see :meth:`_size_after_vacuum`) and by the disk space that VACUUM and
        the WAL truncation return, because DELETE alone changes neither the file
        nor the free space.  A single VACUUM and a WAL truncation then really
        return the space; when the limits already hold once those two have run,
        retention is not shortened at all.

        Rungs that cut raw samples leave the rollup retention as configured;
        only the last two rungs shorten it, and never below what is configured
        (a longer cutoff than the configured one deletes nothing).

        The rungs run in one transaction, so they can be taken back.  When free
        space is the problem, a rung only counts if the disk can then hold the
        VACUUM (about twice the result); if even the last rung cannot get
        there, cutting returns no space, and the guard keeps only as many rungs
        as leave ``_GUARD_HOLD_SLACK`` of the file reusable, enough that
        recording stops extending the file.

        A free-space floor the last rung cannot meet is given up, since cutting
        would lose the history for nothing, and only the size cap cuts.  That
        is judged by the least a VACUUM can leave, not by the estimate, which
        runs above the result: where the estimate says the floor is out of
        reach but its error leaves room, the guard cuts to the last rung and the
        VACUUM shows whether the floor is met; when it is not, the guard says so
        in a ``db_guard_error`` and tries again at the next hourly check.

        Parameters
        ----------
        max_bytes:
            Maximum allowed DB size in bytes.  ``None`` skips the DB-size
            check (min_free_bytes alone governs).
        min_free_bytes:
            Minimum required free disk space in bytes.  ``None`` skips the
            free-space check.

        Returns
        -------
        dict with keys:
            ``triggered`` (bool); when triggered also ``steps`` (list[str]),
            ``size_before`` (int), ``size_after`` (int) and ``vacuumed``
            (bool, False when the VACUUM was skipped or failed).
        """

        def fits(size: int) -> bool:
            """Would the DB be *size* bytes and the limits still hold?"""
            if max_bytes is not None and size > max_bytes:
                return False
            if min_free_bytes is not None:
                returned = self._disk_bytes() - size
                if self._free_bytes() + returned < min_free_bytes:
                    return False
            return True

        if max_bytes is None and min_free_bytes is None:
            return {"triggered": False}

        size_before = self._disk_bytes()
        # An open implicit transaction would block both the checkpoint and the
        # VACUUM.  A WAL left at its high-water mark would count as DB size, so
        # give it back before measuring (the guard runs right after the hourly
        # delete).
        self.conn.commit()
        self._truncate_wal(wait=False)
        if fits(self._disk_bytes()):
            return {"triggered": False}

        low_disk = min_free_bytes is not None and self._free_bytes() < min_free_bytes

        def can_vacuum(size: int) -> bool:
            # The WAL the cuts grew is given back before the VACUUM runs.
            return self._free_bytes() + self._wal_bytes() >= 2 * size

        def goal(size: int) -> bool:
            return fits(size) and (can_vacuum(size) or not low_disk)

        def floor_out_of_reach() -> bool:
            """Would the free space fall short of the floor even if a VACUUM
            left the least it can?  The estimate runs above the real size, so
            a floor it misses may still be met."""
            if min_free_bytes is None:
                return False
            least = self._vacuum_size_bounds()[0]
            return self._free_bytes() + self._disk_bytes() - least < min_free_bytes

        file_bytes = self.path.stat().st_size
        unreachable = False
        applied: List[str] = []
        sizes: List[int] = []
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            sizes.append(self._size_after_vacuum())
            for i, (step_name, raw_arg, rollup_arg) in enumerate(_GUARD_LADDER):
                if goal(sizes[-1]):
                    break
                self.conn.execute(f"SAVEPOINT guard_{i}")
                self._delete_expired(*self._expiry_cutoffs(raw_arg, rollup_arg))
                applied.append(step_name)
                sizes.append(self._size_after_vacuum())
            keep = len(applied)
            if not goal(sizes[-1]):
                if not can_vacuum(sizes[-1]):
                    keep = _fewest_rungs_within(
                        sizes, (1 - _GUARD_HOLD_SLACK) * file_bytes
                    )
                elif floor_out_of_reach():
                    # Not even the least a VACUUM can leave at the bottom rung
                    # returns enough: cutting would lose the history without
                    # ever reaching the floor, so only the size cap decides how
                    # far to cut.  When the estimate misses the floor but its
                    # error leaves room, every rung stays and the VACUUM that
                    # follows settles it.
                    unreachable = True
                    keep = _fewest_rungs_within(sizes, max_bytes)
            if keep < len(applied):
                self.conn.execute(f"ROLLBACK TO guard_{keep}")
            self.conn.commit()
        except (sqlite3.Error, OSError) as exc:
            # Do not silently swallow: a recurring retention failure would
            # otherwise let the DB grow unbounded with no trace.
            self.conn.rollback()
            logger.warning("DBサイズガード: retention 失敗: %s", exc)
            applied, keep = [], 0
            sizes = sizes[:1] or [self._size_after_vacuum()]
            self._guard_event("db_guard_error", f"retention 失敗: {exc}")

        steps = applied[:keep]
        for step_name, size in zip(steps, sizes[1:]):
            self._guard_event(
                "db_guard",
                f"{step_name}: DB={size // MiB}MB (VACUUM 後の見込み)",
            )

        if unreachable and min_free_bytes is not None:
            self._guard_event(
                "db_guard_error",
                f"空きの下限 {min_free_bytes // MiB}MB は、DB を最も短い保持にしても"
                "満たせないため、これ以上保持期間を縮めません",
            )
        self._truncate_wal()
        vacuumed = self._vacuum(sizes[keep])
        wal_failure = self._truncate_wal()
        size_after = self._disk_bytes()
        if vacuumed and not unreachable and min_free_bytes is not None:
            free_after = self._free_bytes()
            if free_after < min_free_bytes:
                self._guard_event(
                    "db_guard_error",
                    f"VACUUM のあとも空きが下限に {(min_free_bytes - free_after) // 1024}KB"
                    f" 届きません (空き {free_after // MiB}MB、下限 {min_free_bytes // MiB}MB)",
                )
        wal_mb = self._wal_bytes() // MiB
        if wal_failure is None:
            wal_note = "WAL 切り詰め済み"
        elif wal_failure == "reader":
            wal_note = f"WAL {wal_mb}MB は読み取り中のため次回に切り詰め"
        else:
            wal_note = f"WAL {wal_mb}MB の切り詰めに失敗: {wal_failure}"
        self._guard_event(
            "db_guard_reclaim",
            f"DB={size_before // MiB}MB -> {size_after // MiB}MB"
            f" (VACUUM {'済み' if vacuumed else '未実行'}, {wal_note})",
        )
        return {
            "triggered": True,
            "steps": steps,
            "size_before": size_before,
            "size_after": size_after,
            "vacuumed": vacuumed,
        }

    def record_event(self, kind: str, detail: str = "") -> None:
        """Insert one row into ``ops_events`` immediately (see :meth:`_commit`)."""
        self._commit(_INSERT_EVENT, _event_row(kind, detail))

    def _commit(self, sql: str, values: tuple) -> None:
        """Write one row now.

        When the DB cannot be written the error is raised, and the row goes in
        with the next flush that succeeds, like the samples.
        """
        try:
            with self.conn:
                self.conn.execute(sql, values)
        except sqlite3.Error:
            self._unsaved_events.append((sql, values))
            raise

    def record_spike(
        self,
        *,
        trigger_type: str,
        psi_snapshot: str,
        top_processes: str,
        top_cgroups: str,
    ) -> None:
        """Commit one ``spike_events`` row immediately (see :meth:`_commit`).

        The JSON payload columns are encoded by :mod:`procdiag.spikes`; the row
        is self-contained (it carries the culprit snapshot inline), so a single
        atomic insert is all the durability a spike needs.
        """
        self._commit(
            "INSERT INTO spike_events "
            "(ts, trigger_type, psi_snapshot, top_processes, top_cgroups) "
            "VALUES (?, ?, ?, ?, ?)",
            (time.time(), trigger_type, psi_snapshot, top_processes, top_cgroups),
        )

    def set_meta(self, key: str, value: str) -> None:
        """Upsert a key-value pair in the ``meta`` table (caller commits)."""
        self.conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value)
        )

    def write_meta(self, entries: Dict[str, str]) -> None:
        """Upsert several ``meta`` entries and commit them together."""
        with self.conn:
            for key, value in entries.items():
                self.set_meta(key, value)

    # ------------------------------------------------------------------
    # Read path
    # ------------------------------------------------------------------

    def meta(self) -> Dict[str, str]:
        """Return all rows from the ``meta`` table as a plain dict."""
        rows = self.conn.execute("SELECT key, value FROM meta").fetchall()
        return {r["key"]: r["value"] for r in rows}

    def _tables(self, table: str) -> List[str]:
        """The tables whose rows together are what reading *table* returns."""
        if table == "proc_rollup_1m" and self.has_table("proc_pid_rollup_1m"):
            return [table, "proc_pid_rollup_1m"]
        return [table]

    def _selects(self, table: str) -> List[str]:
        """The SELECTs whose rows together are what reading *table* returns.

        ``proc_rollup_1m`` reads as the 1-minute process rollup with a ``pid``
        column: its own rows, rolled up per program before schema 5 (``pid``
        NULL), and the per-process rows of ``proc_pid_rollup_1m``.  A DB from
        before schema 5 opened read-only has only the former, and one from
        before schema 10 has no ``rss_file_avg``.
        """
        if table != "proc_rollup_1m":
            return [f"SELECT * FROM {table}"]
        return [
            f"SELECT {', '.join(self._columns_or_null(name))} FROM {name}"
            for name in self._tables(table)
        ]

    def _columns_or_null(self, table: str) -> List[str]:
        """The columns of ``proc_pid_rollup_1m``, NULL where *table* lacks one."""
        present = _table_columns(self.conn, table)
        return [
            column if column in present else f"NULL AS {column}"
            for column in TABLE_COLUMNS["proc_pid_rollup_1m"]
        ]

    def _source(self, table: str) -> str:
        """*table* for a FROM clause (see :meth:`_selects`)."""
        if table != "proc_rollup_1m":
            return table
        return f"({' UNION ALL '.join(self._selects(table))})"

    def series(
        self,
        table: str,
        column: str,
        *,
        subject_col: Optional[str] = None,
        subject: Any = None,
        since: Optional[float] = None,
        until: Optional[float] = None,
    ) -> List[Tuple[float, float]]:
        """Return ``(ts, value)`` pairs from *table* for *column*.

        ``sys_rollup_1m`` uses ``ts_min`` as its timestamp column; all others
        use ``ts``.  The caller does not need to know which.

        When *subject_col* and *subject* are both given, the query is filtered
        to rows where ``subject_col = subject``.
        """
        ts_col = _ts_column(table)
        q = (
            f"SELECT {ts_col}, {column} FROM {self._source(table)}"
            f" WHERE {column} IS NOT NULL"
        )
        params: List[Any] = []

        if subject_col is not None and subject is not None:
            q += f" AND {subject_col} = ?"
            params.append(subject)
        window, window_params = _window_filter(ts_col, since, until)
        q += f"{window} ORDER BY {ts_col}"
        params += window_params

        return [(r[0], r[1]) for r in self.conn.execute(q, params)]

    def rows(
        self,
        table: str,
        *,
        since: Optional[float] = None,
        until: Optional[float] = None,
        where: Optional[str] = None,
        params: tuple = (),
    ) -> List[sqlite3.Row]:
        """Return raw rows from *table* with optional time and custom filters.

        ``proc_rollup_1m`` reads as the 1-minute process rollup of every schema
        version, with a ``pid`` column (see :meth:`_selects`).  On a read-only
        Storage the result is cached by query arguments so that
        several rules sharing the same window do not each re-scan the table.
        The returned list is a shared read-only view — callers must not mutate
        it (``sqlite3.Row`` itself is immutable).
        """
        cache_key = (table, since, until, where, params)
        if self._rows_cache is not None:
            cached = self._rows_cache.get(cache_key)
            if cached is not None:
                return cached

        # Registry/meta tables have no timestamp column, so time filtering and
        # ordering do not apply to them.
        ts_col = _ts_column(table)
        if ts_col is None and (since is not None or until is not None):
            raise ValueError(
                f"テーブル {table} には時刻列がないため since/until は使えません"
            )
        window, p = _window_filter(ts_col, since, until)
        conditions = "1=1" + window
        if where:
            conditions += f" AND ({where})"
            p.extend(params)
        # Each SELECT filtered on its own, so that SQLite merges their rows in
        # time order from the indexes instead of sorting the whole window.
        selects = self._selects(table)
        q = " UNION ALL ".join(f"{select} WHERE {conditions}" for select in selects)
        if ts_col is not None:
            q += f" ORDER BY {ts_col}"

        result = self.conn.execute(q, p * len(selects)).fetchall()
        if self._rows_cache is not None:
            self._rows_cache[cache_key] = result
        return result

    def proc_cpu_used(
        self, since: float, until: float
    ) -> Dict[Tuple[int, Optional[int]], float]:
        """``{(proc_id, pid): cpu}``, each process's ``cpu_avg`` summed over the
        minutes *since* to *until*.  The pid is None as in :meth:`rows`."""
        window, params = _window_filter("ts_min", since, until)
        used = self.conn.execute(
            f"SELECT proc_id, pid, SUM(cpu_avg) FROM {self._source('proc_rollup_1m')}"
            f" WHERE cpu_avg IS NOT NULL{window} GROUP BY proc_id, pid",
            params,
        )
        return {(proc_id, pid): cpu for proc_id, pid, cpu in used}

    def proc_rollup_columns(
        self, since: float, until: float
    ) -> Dict[Tuple[int, Optional[int]], Dict[str, tuple]]:
        """The 1-minute rollup of each process, as columns in time order.

        ``{(proc_id, pid): {"ts_min": ..., "rss_held_avg": ..., "fds_max": ...,
        "threads_max": ...}}``.  The pid is None for the rows rolled up per
        program before schema 5.  ``rss_held_avg`` is the RSS without the pages
        of mapped files.  A process for which those were never recorded (before
        schema 10, on an old kernel) has its whole RSS there; one for which they
        were recorded from some minute on has None before it, because the two
        do not make one series.  Cached like :meth:`rows`, so that the leak
        rules sort the rows of a long recording by process once between them.
        """
        cache_key = (since, until)
        if self._proc_columns_cache is not None:
            cached = self._proc_columns_cache.get(cache_key)
            if cached is not None:
                return cached
        columns = ("ts_min", "rss_avg", "rss_held_avg", "fds_max", "threads_max")
        window, params = _window_filter("ts_min", since, until)
        # Plain tuples: a sqlite3.Row per row would cost as much as the query.
        cursor = self.conn.cursor()
        cursor.row_factory = None
        by_process: Dict[Tuple[int, Optional[int]], List[tuple]] = defaultdict(list)
        for table in self._tables("proc_rollup_1m"):
            source = f"(SELECT {', '.join(self._columns_or_null(table))} FROM {table})"
            for row in cursor.execute(
                "SELECT proc_id, pid, ts_min, rss_avg, rss_avg - rss_file_avg,"
                f" fds_max, threads_max FROM {source} WHERE 1=1{window}"
                " ORDER BY ts_min",
                params,
            ):
                by_process[row[:2]].append(row)
        result = {
            process: dict(zip(columns, tuple(zip(*rows))[2:]))
            for process, rows in by_process.items()
        }
        for process_columns in result.values():
            whole = process_columns.pop("rss_avg")
            if all(held is None for held in process_columns["rss_held_avg"]):
                process_columns["rss_held_avg"] = whole
        if self._proc_columns_cache is not None:
            self._proc_columns_cache[cache_key] = result
        return result

    def counts(self) -> Dict[str, Any]:
        """Return per-table row counts and the DB file size in bytes.

        A table an older DB does not have yet counts as 0 rows.
        """
        present = {
            r[0]
            for r in self.conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        result: Dict[str, Any] = {}
        for tbl in _ALL_TABLES:
            if tbl in present:
                row = self.conn.execute(f"SELECT COUNT(*) AS c FROM {tbl}").fetchone()
                result[tbl] = row["c"]
            else:
                result[tbl] = 0
        try:
            result["db_bytes"] = self.path.stat().st_size
        except OSError:
            result["db_bytes"] = 0
        return result

    def time_bounds(
        self,
        table: str,
        since: Optional[float] = None,
        until: Optional[float] = None,
        *,
        before: Optional[float] = None,
    ) -> Optional[Tuple[float, float]]:
        """Return ``(min_ts, max_ts)`` of *table*, or ``None`` when it is empty.

        *since* / *until* restrict the rows like :meth:`rows` (inclusive);
        *before* is an exclusive upper bound.
        Aggregated in SQL so callers that only need the recorded span (status,
        window detection) never materialise a long recording into Python.
        """
        ts_col = _ts_column(table)
        window, params = _window_filter(ts_col, since, until)
        if before is not None:
            window += f" AND {ts_col} < ?"
            params.append(before)
        # One aggregate per SELECT: SQLite takes a lone MIN or MAX from the end
        # of the index, but reads every row in range for the two together.
        rows = [
            self.conn.execute(
                f"SELECT (SELECT MIN({ts_col}) {source}), (SELECT MAX({ts_col}) {source})",
                params * 2,
            ).fetchone()
            for source in (
                f"FROM {name} WHERE 1=1{window}" for name in self._tables(table)
            )
        ]
        return _span((float(lo), float(hi)) for lo, hi in rows if lo is not None)

    def self_cpu_stats(
        self, since: Optional[float] = None, until: Optional[float] = None
    ) -> Tuple[Optional[float], Optional[float]]:
        """Return ``(avg, max)`` of procdiag's own CPU% in ``sys_samples``.

        Both are ``None`` when no sample carries a ``self_cpu`` value.
        """
        window, params = _window_filter("ts", since, until)
        row = self.conn.execute(
            "SELECT AVG(self_cpu) AS avg, MAX(self_cpu) AS max FROM sys_samples "
            "WHERE self_cpu IS NOT NULL" + window,
            params,
        ).fetchone()
        return row["avg"], row["max"]

    def missing_io_ratio(self, since: float, until: float) -> Optional[float]:
        """Fraction of ``proc_samples`` rows whose I/O counters were unreadable.

        Non-root recording cannot read other users' ``io_counters``; the ratio
        tells the report how much the I/O rules can be trusted.  The first row
        of a process that was there before the recording has no delta even when
        its counters can be read.  That
        matters only in a short range, where the processes are looked at one by
        one (in a long one it takes seconds).  ``None`` when nothing was measured:
        no process samples, or in a short range none with a second row.
        """
        source = (
            "SELECT 1 AS n, io_read_delta IS NULL AS missing "
            "FROM proc_samples WHERE ts >= ? AND ts <= ?"
        )
        if until - since <= _SHORT_RANGE_SEC:
            source = (
                "SELECT COUNT(*) AS n, COUNT(*) * (COUNT(io_read_delta) = 0) AS missing "
                "FROM proc_samples WHERE ts >= ? AND ts <= ? "
                "GROUP BY proc_id, pid HAVING COUNT(*) > 1"
            )
        row = self.conn.execute(
            f"SELECT SUM(n) AS total, SUM(missing) AS missing FROM ({source})",
            (since, until),
        ).fetchone()
        return row["missing"] / row["total"] if row["total"] else None

    def recent_events(self, limit: int) -> List[sqlite3.Row]:
        """Return the newest *limit* ``ops_events`` rows, oldest first.

        What a session could not observe (``unobserved``, up to five rows at
        its start) is a fact about the session, not a recent event: it would
        push the stops and gaps out of a short list.  ``check`` reports it.
        """
        rows = self.conn.execute(
            "SELECT * FROM ops_events WHERE kind != 'unobserved'"
            " ORDER BY ts DESC, rowid DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return rows[::-1]

    # ------------------------------------------------------------------
    # Registry upsert helpers (used by T03 samplers)
    # ------------------------------------------------------------------

    def proc_id_for(
        self,
        name: str,
        cmdline_hash: str,
        cmdline_sample: str,
        ts: float,
    ) -> int:
        """Upsert a process into ``proc_registry`` and return its ``proc_id``.

        A new identity's row is committed before its id is returned, so a
        failed flush can never roll it back and hand the id to another
        program.  So is the ``last_seen`` of one that has not been seen lately,
        so that a ``procdiag prune`` beside the recorder leaves its row; that of
        another is written by the next flush.  The id is looked up every time,
        because such a prune may have deleted the row before.  ``name`` and
        ``cmdline_sample`` are stored as :func:`storable_text`.
        """
        name = storable_text(name)
        known = self.conn.execute(
            "SELECT proc_id FROM proc_registry"
            " WHERE name=? AND cmdline_hash=? AND last_seen >= ?",
            (name, cmdline_hash, ts - _LAST_SEEN_LAG_SEC),
        ).fetchone()
        if known is not None:
            self._registry_updates[_SET_PROC_LAST_SEEN][known[0]] = (ts,)
            return known[0]
        with self.conn:
            self.conn.execute(
                "INSERT INTO proc_registry (name, cmdline_hash, cmdline_sample, "
                "first_seen, last_seen) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(name, cmdline_hash) DO UPDATE SET last_seen=excluded.last_seen",
                (name, cmdline_hash, storable_text(cmdline_sample), ts, ts),
            )
            return self.conn.execute(
                "SELECT proc_id FROM proc_registry WHERE name=? AND cmdline_hash=?",
                (name, cmdline_hash),
            ).fetchone()[0]

    def cg_id_for(self, unit_path: str, ts: float) -> int:
        """Upsert a cgroup unit into ``cgroup_registry`` and return ``cg_id``.

        Looked up and committed like :meth:`proc_id_for`.
        """
        unit_path = storable_text(unit_path)
        known = self.conn.execute(
            "SELECT cg_id FROM cgroup_registry WHERE unit_path=? AND last_seen >= ?",
            (unit_path, ts - _LAST_SEEN_LAG_SEC),
        ).fetchone()
        if known is not None:
            self._registry_updates[_SET_CG_LAST_SEEN][known[0]] = (ts,)
            return known[0]
        with self.conn:
            self.conn.execute(
                "INSERT INTO cgroup_registry (unit_path, first_seen, last_seen) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(unit_path) DO UPDATE SET last_seen=excluded.last_seen",
                (unit_path, ts, ts),
            )
            return self.conn.execute(
                "SELECT cg_id FROM cgroup_registry WHERE unit_path=?", (unit_path,)
            ).fetchone()[0]

    # ------------------------------------------------------------------
    # Registry reverse lookups (id -> human label)
    # ------------------------------------------------------------------

    def proc_name(self, proc_id: int) -> str:
        """Return the registered process name for *proc_id*.

        Falls back to ``"proc_{proc_id}"`` when the id is not in
        ``proc_registry``.  Centralises the name lookup that the diagnosis
        rules previously inlined as raw SQL.
        """
        row = self.conn.execute(
            "SELECT name FROM proc_registry WHERE proc_id = ?", (proc_id,)
        ).fetchone()
        return row["name"] if row else f"proc_{proc_id}"

    def proc_identities(self) -> Dict[int, ProcIdentity]:
        """``{proc_id: ProcIdentity}`` for every registered process.

        ``(name, cmdline_hash)`` is ``proc_registry``'s UNIQUE key and is
        stable across DBs.
        """
        return {
            r["proc_id"]: ProcIdentity(
                r["name"], r["cmdline_hash"], r["cmdline_sample"]
            )
            for r in self.rows("proc_registry")
        }

    def proc_first_seen(self, proc_id: int) -> Optional[float]:
        """Return the ``first_seen`` timestamp for *proc_id*, or None.

        Used by MEM-LEAK-01 to tell whether a leaking process identity predates
        the current boot (i.e. the leak recurred across a reboot).
        """
        row = self.conn.execute(
            "SELECT first_seen FROM proc_registry WHERE proc_id = ?", (proc_id,)
        ).fetchone()
        if row is None or row["first_seen"] is None:
            return None
        return float(row["first_seen"])

    def window_bounds(self) -> Optional[tuple[float, float, bool]]:
        """Return ``(min_ts, max_ts, used_rollup_fallback)`` or None if empty.

        Prefers raw ``sys_samples``; falls back to ``sys_rollup_1m`` (with the
        flag set) so diagnosis can derive its observation window without reaching
        into ``Storage.conn`` directly.  Rows stamped in the future are left
        out (see :meth:`future_bounds`).
        """
        horizon = _clock_horizon()
        bounds = self.time_bounds("sys_samples", before=horizon)
        if bounds is not None:
            return bounds[0], bounds[1], False
        bounds = self.time_bounds("sys_rollup_1m", before=horizon)
        if bounds is not None:
            return bounds[0], bounds[1], True
        return None

    def system_bounds(
        self,
        since: Optional[float] = None,
        until: Optional[float] = None,
        *,
        before: Optional[float] = None,
    ) -> Optional[Tuple[float, float]]:
        """Return ``(min_ts, max_ts)`` over ``sys_samples`` and ``sys_rollup_1m``
        combined, or ``None`` when neither has a row in range.

        Bounds as in :meth:`time_bounds`.  Rows stamped in the future are left
        out (see :meth:`future_bounds`).
        """
        horizon = _clock_horizon()
        before = horizon if before is None else min(before, horizon)
        return _span(
            self.time_bounds(table, since, until, before=before)
            for table in ("sys_samples", "sys_rollup_1m")
        )

    def recorded_bounds(self) -> Optional[Tuple[float, float]]:
        """First and last moment recorded, or ``None`` without system rows.

        :meth:`system_bounds`, except that the start is the first sample when the
        oldest rollup is of that sample's minute: the rollup is stamped with the
        start of the minute, up to 60 s before anything was recorded.
        """
        bounds = self.system_bounds()
        samples = self.time_bounds("sys_samples", before=_clock_horizon())
        if bounds is None or samples is None or bounds[0] < _minute(samples[0]):
            return bounds
        return samples[0], bounds[1]

    def events_end(self, until: float) -> float:
        """Where a window ending at *until* stops reading event rows.

        A stop reads the kernel log and the services once more and a flush that
        recovers from a write outage records what it dropped; both are stored
        after the last system sample.  A window that reaches that sample takes
        in what was stored after it (up to the clock horizon), one that ends
        earlier ends where it says.
        """
        last = self.system_bounds()
        if last is not None and until >= last[1]:
            return max(until, _clock_horizon())
        return until

    def future_bounds(self) -> Optional[Tuple[float, float]]:
        """``(min_ts, max_ts)`` of the system rows stamped in the future.

        They were written while the clock ran ahead and it has been set back
        since (a real-time clock kept in local time, corrected by NTP after
        boot), so no window includes them.
        """
        horizon = _clock_horizon()
        return _span(
            self.time_bounds(table, since=horizon)
            for table in ("sys_samples", "sys_rollup_1m")
        )

    def system_holes(
        self, since: float, until: float, *, longer_than: float
    ) -> List[Tuple[float, float]]:
        """Stretches of ``[since, until]`` longer than *longer_than* seconds
        with no row in ``sys_samples`` or ``sys_rollup_1m``, oldest first."""
        rows = self.conn.execute(
            "SELECT prev, ts FROM ("
            " SELECT ts, LAG(ts) OVER (ORDER BY ts) AS prev FROM ("
            "  SELECT :lo AS ts UNION ALL SELECT :hi"
            "  UNION ALL SELECT ts FROM sys_samples WHERE ts BETWEEN :lo AND :hi"
            "  UNION ALL SELECT ts_min FROM sys_rollup_1m"
            "   WHERE ts_min BETWEEN :lo AND :hi))"
            " WHERE ts - prev > :gap",
            {"lo": since, "hi": until, "gap": longer_than},
        ).fetchall()
        return [(float(prev), float(ts)) for prev, ts in rows]

    def proc_fd_limits(self, proc_id: int) -> Optional[Tuple[int, int]]:
        """Return the recorded ``(soft, hard)`` RLIMIT_NOFILE for *proc_id*.

        ``None`` when it was never readable (other user's process while
        recording non-root) or the DB predates schema v4.
        """
        if not self.has_column("proc_registry", "fd_soft_limit"):
            return None
        row = self.conn.execute(
            "SELECT fd_soft_limit AS soft, fd_hard_limit AS hard "
            "FROM proc_registry WHERE proc_id = ?",
            (proc_id,),
        ).fetchone()
        if row is None or row["soft"] is None:
            return None
        return int(row["soft"]), int(row["hard"])

    def cg_unit_path(self, cg_id: int) -> str:
        """Return the registered cgroup unit path for *cg_id*.

        Falls back to ``str(cg_id)`` when the id is not in ``cgroup_registry``.
        """
        row = self.conn.execute(
            "SELECT unit_path FROM cgroup_registry WHERE cg_id = ?", (cg_id,)
        ).fetchone()
        return row["unit_path"] if row else str(cg_id)

    def set_proc_fd_limits(self, proc_id: int, soft: int, hard: int) -> None:
        """Record a process identity's FD limits (the next flush writes them)."""
        self._registry_updates[_SET_PROC_FD_LIMITS][proc_id] = (soft, hard)

    # ------------------------------------------------------------------
    # Recording sessions (unclean-shutdown detection)
    # ------------------------------------------------------------------

    def start_session(
        self, *, boot_time: float, hostname: str, procdiag_version: str
    ) -> int:
        """Open a ``sessions`` row for this record run and return its id."""
        now = time.time()
        with self.conn:
            self._last_event_before_session = self.conn.execute(
                "SELECT COALESCE(MAX(rowid), 0) FROM ops_events"
            ).fetchone()[0]
            cur = self.conn.execute(
                "INSERT INTO sessions (started_ts, boot_time, hostname, "
                "procdiag_version, last_alive_ts) VALUES (?, ?, ?, ?, ?)",
                (now, boot_time, hostname, procdiag_version, now),
            )
        return int(cur.lastrowid)

    def touch_session(self, session_id: int) -> None:
        """Advance the session's ``last_alive_ts`` (a cheap heartbeat).

        After a power cut this is the last moment the recorder was known to be
        running — the best estimate of when the host went down.
        """
        with self.conn:
            self.conn.execute(
                "UPDATE sessions SET last_alive_ts=? WHERE session_id=?",
                (time.time(), session_id),
            )

    def shift_session(self, session_id: int, step: float, boot_time: float) -> None:
        """Move the start of the running session by the *step* its clock was set by.

        Sessions are told apart and matched with the samples by these times, so
        a start read off a clock that was wrong at boot must follow it.
        """
        with self.conn:
            self.conn.execute(
                "UPDATE sessions SET started_ts=started_ts+?, boot_time=? "
                "WHERE session_id=?",
                (step, boot_time, session_id),
            )
            # What the session could not observe was noted when it opened.
            self.conn.execute(
                "UPDATE ops_events SET ts=ts+? WHERE kind='unobserved' AND rowid>?",
                (step, self._last_event_before_session),
            )
            self.set_meta("boot_time", str(boot_time))

    def end_session(self, session_id: int) -> None:
        """Mark the session as stopped cleanly (SIGTERM/SIGINT/duration)."""
        now = time.time()
        with self.conn:
            self.conn.execute(
                "UPDATE sessions SET last_alive_ts=?, stopped_ts=? WHERE session_id=?",
                (now, now, session_id),
            )

    def sessions(self) -> List[sqlite3.Row]:
        """All recording sessions, oldest first ([] for a pre-v4 DB)."""
        if not self.has_table("sessions"):
            return []
        return self.conn.execute(
            "SELECT * FROM sessions ORDER BY session_id"
        ).fetchall()

    def record_unobserved(self, capability: Capability, reason: str) -> int:
        """Note that the running session cannot observe *capability*.

        Returns the event's id, for :meth:`forget_unobserved`.
        """
        with self.conn:
            return self._insert_event("unobserved", f"{capability.value}: {reason}")

    def forget_unobserved(self, event_id: int) -> None:
        """Take back what :meth:`record_unobserved` noted, for a sampler that read after all."""
        with self.conn:
            self.conn.execute(
                "DELETE FROM ops_events WHERE rowid = ? AND kind = 'unobserved'",
                (event_id,),
            )

    def unobserved_periods(self) -> List[Unobserved]:
        """When the recordings in this DB could not observe what, and why.

        A session's ``unobserved`` events hold for the whole session.
        Everything before the first session was recorded by procdiag 0.3 or
        older; so was a whole DB without sessions that a recorder wrote
        (``meta`` has ``procdiag_version``).  A DB written by other means
        (tests, tools) without sessions is taken as fully observed.
        """
        starts = self._session_starts()
        periods = []
        if starts or "procdiag_version" in self.meta():
            # Rollup rows of the first session's first minute carry its start.
            first = _minute(starts[0]) if starts else math.inf
            periods = [
                Unobserved(c, _BEFORE_SESSIONS_REASON, -math.inf, first)
                for c in _BEFORE_SESSIONS
            ]
        for _, since, until, detail in self.session_events("unobserved"):
            name, _, reason = detail.partition(": ")
            try:
                capability = Capability(name)
            except ValueError:  # named by a newer procdiag
                continue
            periods.append(Unobserved(capability, reason, since, until))
        return periods

    def session_events(self, kind: str) -> List[Tuple[float, float, float, str]]:
        """``(ts, since, until, detail)`` of each *kind* ops_event, oldest first.

        ``[since, until)`` is the session the event was logged in, until the
        next one starts (``inf`` for the last).  *since* is the start of the
        session's first minute, the time its first rollup rows carry.
        """
        starts = self._session_starts()
        rows = self.rows("ops_events", where="kind = ?", params=(kind,))
        result = []
        for r in sorted(rows, key=lambda r: r["ts"]):
            ts = float(r["ts"])
            i = bisect.bisect_right(starts, ts)
            since = _minute(starts[i - 1] if i else ts)
            until = starts[i] if i < len(starts) else math.inf
            result.append((ts, since, until, r["detail"] or ""))
        return result

    def _session_starts(self) -> List[float]:
        return sorted(float(r["started_ts"]) for r in self.sessions())

    def has_values(self, table: str, column: str, since: float, until: float) -> bool:
        """Whether *table* has a non-NULL *column* in ``[since, until]``."""
        ts_col = _ts_column(table)
        row = self.conn.execute(
            f"SELECT 1 FROM {self._source(table)} WHERE {column} IS NOT NULL"
            f" AND {ts_col} >= ? AND {ts_col} <= ? LIMIT 1",
            (since, until),
        ).fetchone()
        return row is not None

    # ------------------------------------------------------------------
    # Schema introspection (old DBs opened read-only lack newer objects)
    # ------------------------------------------------------------------

    def has_table(self, table: str) -> bool:
        """Whether *table* exists — False for objects added after this DB's version."""
        row = self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return row is not None

    def has_column(self, table: str, column: str) -> bool:
        """Whether *table* has *column* (see :meth:`has_table`)."""
        return column in _table_columns(self.conn, table)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def close(self) -> None:
        """Flush remaining buffer and close the connection, even when the flush fails.

        SQLite leaves the ``-wal`` of a moved file as it is.  Its rows would be
        missing from the file, wherever it is now, and be read as part of the
        next DB at this path, so they are written back first.  When they cannot
        be (the file was deleted, which a move to another disk does too, or a
        reader holds them) the ``-wal`` is set aside.  A file that was emptied
        gets nothing more.
        """
        loss = self.file_loss()
        wal = Path(f"{self.path}-wal")
        leaves_wal = False
        try:
            if loss in (FileLoss.MOVED, FileLoss.DELETED):
                with suppress(OSError):
                    leaves_wal = _identity(wal.stat()) in _open_files()
            if not self._read_only and loss is not FileLoss.EMPTIED:
                self.flush(reason="close")
                if loss is FileLoss.MOVED:
                    self._truncate_wal()
        finally:
            self.conn.close()
            if leaves_wal:
                self._set_wal_aside(wal)
            if self._drop_wal_files:
                drop_idle_wal_files(self.path)

    def __enter__(self) -> "Storage":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def _set_wal_aside(self, wal: Path) -> None:
        """Rename what is left in the ``-wal`` of a DB that is no longer there."""
        saved = wal.with_name(f"{wal.name}.saved")
        try:
            if wal.stat().st_size == 0:
                return
            wal.replace(saved)
        except OSError as exc:
            logger.warning("記録の残り (%s) を別の名前にできません: %s", wal, exc)
            return
        logger.warning(
            "まだ DB のファイルに書いていなかった新しい記録を %s に残しました。"
            "DB を別の場所へ移したときは、これを移した先のファイルの隣に"
            "「<移した先のファイル名>-wal」という名前で置くと、続きとして読めます。"
            "DB を消したのなら、これも消してかまいません",
            saved,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _insert_event(self, kind: str, detail: str) -> int:
        """Insert an ops_event inside the caller's transaction (no commit); its id."""
        cur = self.conn.execute(_INSERT_EVENT, _event_row(kind, detail))
        return int(cur.lastrowid)


# ---------------------------------------------------------------------------
# Module-level pure helpers
# ---------------------------------------------------------------------------


_INSERT_EVENT = "INSERT INTO ops_events (ts, kind, detail) VALUES (?, ?, ?)"


def _event_row(kind: str, detail: str) -> Tuple[float, str, str]:
    """An ``ops_events`` row of now; *detail* may name a host path or process."""
    return time.time(), kind, storable_text(detail)


def _window_filter(
    ts_col: Optional[str], since: Optional[float], until: Optional[float]
) -> Tuple[str, List[Any]]:
    sql = ""
    params: List[Any] = []
    if since is not None:
        sql += f" AND {ts_col} >= ?"
        params.append(since)
    if until is not None:
        sql += f" AND {ts_col} <= ?"
        params.append(until)
    return sql, params


def _span(
    bounds: Iterable[Optional[Tuple[float, float]]],
) -> Optional[Tuple[float, float]]:
    found = [pair for pair in bounds if pair is not None]
    if not found:
        return None
    return min(lo for lo, _ in found), max(hi for _, hi in found)


def _minute(ts: float) -> float:
    """Start of the minute *ts* falls in (the ``ts_min`` of its rollup row)."""
    return int(ts / 60) * 60.0


def _fewest_rungs_within(sizes: List[int], limit: Optional[float]) -> int:
    """How many rungs to keep so the estimate is at most *limit*.

    ``sizes[i]`` is the estimate after *i* rungs; all of them are kept when
    none is within *limit*, and none when there is no limit.
    """
    return next(
        (i for i, size in enumerate(sizes) if limit is None or size <= limit),
        len(sizes) - 1,
    )


def _storable_row(row: tuple) -> tuple:
    """Return *row* with every text value passed through :func:`storable_text`."""
    return tuple(storable_text(v) if isinstance(v, str) else v for v in row)


def _non_null(rows: List[sqlite3.Row], col: str) -> List[Any]:
    """Return the non-NULL values of *col* across *rows*."""
    return [r[col] for r in rows if r[col] is not None]


def _max(vals: List[Any]) -> Optional[Any]:
    """Return ``max(vals)``, or None for an empty list."""
    return max(vals) if vals else None


def _avg(vals: List[float]) -> Optional[float]:
    """Return arithmetic mean, or None for an empty list."""
    if not vals:
        return None
    return sum(vals) / len(vals)


def _p95(vals: List[float]) -> Optional[float]:
    """Return the 95th-percentile value, or None for an empty list."""
    if not vals:
        return None
    sorted_vals = sorted(vals)
    idx = int(len(sorted_vals) * 0.95)
    idx = min(idx, len(sorted_vals) - 1)
    return sorted_vals[idx]
