"""Kernel-log anomaly reader (the journal's kernel lines) for recorder, snapshot, rules.

Production-floor PCs "freeze" or "fall over" for reasons that only the kernel
log states plainly: a failing disk (I/O errors, a filesystem remounted
read-only), hung tasks, machine-check (hardware) errors, segfaulting
applications, or a USB device dropping off the bus.  This module classifies
those lines into a few kinds; everything else in the kernel log is ignored.

Reading the system journal needs root or the ``systemd-journal`` / ``adm``
group.  Without it ``journalctl`` returns nothing, which callers treat as
"capability unavailable" rather than "no errors".
"""

from __future__ import annotations

import math
import re
from typing import Iterable, List, NamedTuple, Optional, Tuple

from .systemd import run_with_stderr

# The kernel's "oom-kill:" line ends with the victim, after cgroup paths of a few
# hundred characters.
_MAX_MESSAGE = 1000
# What journalctl prints when the --after-cursor value is not a cursor
# ("Failed to seek to cursor: Invalid argument", exit 1).
_CURSOR_REJECTED = "Failed to seek to cursor"

# (kind, Japanese label, pattern).  Order matters: the first match wins, so the
# specific filesystem patterns are tried before the generic "I/O error".
KINDS: Tuple[Tuple[str, str, "re.Pattern[str]"], ...] = (
    ("oom", "OOM Killer", re.compile(r"Out of memory|oom-kill|Killed process", re.I)),
    (
        "fs_error",
        "ファイルシステムエラー",
        re.compile(
            r"EXT4-fs error|EXT4-fs \(.*\): Remounting filesystem read-only"
            r"|XFS \(.*\): (?:Corruption|metadata I/O error"
            r"|Metadata (?:corruption|CRC error) detected|Filesystem has been shut down)"
            r"|BTRFS (?:error|critical)|BTRFS: error \(device"
            r"|Remounting filesystem read-only",
            re.I,
        ),
    ),
    (
        "io_error",
        "ディスク I/O エラー",
        # Block-layer statuses that mean the device failed the request.
        # "operation not supported", the resource and the retry statuses are
        # not disk faults and stay unmatched.
        re.compile(
            r"I/O error|blk_update_request|Buffer I/O error|critical medium error"
            r"|(?:critical (?:target|nexus)|timeout|recoverable transport"
            r"|device offline|protection) error, dev "
            r"|FAILED Result: hostbyte"
            r"|QID \d+ timeout, (?:aborting|reset controller|disable controller)"
            r"|Device not ready; aborting"
            r"|ata\d+(?:\.\d+)?: (?:failed command|exception Emask)",
            re.I,
        ),
    ),
    (
        "hung_task",
        "ハングタスク (処理の停止)",
        re.compile(r"blocked for more than \d+ seconds", re.I),
    ),
    (
        "mce",
        "ハードウェアエラー (MCE)",
        re.compile(r"Machine check|\[Hardware Error\]", re.I),
    ),
    (
        "segfault",
        "アプリケーションの異常終了 (segfault)",
        re.compile(r"segfault at|general protection fault|traps: .* trap", re.I),
    ),
    ("usb_disconnect", "USB 機器の切断", re.compile(r"USB disconnect", re.I)),
    (
        "thermal",
        "温度による制限",
        re.compile(r"temperature above threshold|clock throttled", re.I),
    ),
)
LABELS = {kind: label for kind, label, _ in KINDS}


class CursorRejected(Exception):
    """journalctl says the cursor it was given is not a cursor it can seek to."""


class KernelEvent(NamedTuple):
    ts: float
    kind: str
    message: str


class OomVictim(NamedTuple):
    """The process one kernel line says the OOM killer killed."""

    pid: int
    name: str  # the kernel's: at most 15 characters, and that of a thread for some
    rss: int  # bytes, 0 when the line has no sizes
    cgroup_limit: bool  # a cgroup reached its limit; the host had memory left
    cgroup: Optional[str]  # path of that cgroup, when the line has it
    host_wide: bool = False  # the line says the whole host was out of memory


# "Killed process 1234 (name) total-vm:..., anon-rss:4kB, file-rss:4kB, ...", with
# ", UID 48, " before the name on older kernels.
_KILLED = re.compile(r"Killed process (\d+)(?:, UID \d+,)? \((.*)\)")
_RSS_KB = re.compile(r"\b(?:anon|file|shmem)-rss:(\d+)kB")
# "oom-kill:constraint=...,oom_memcg=/a,task_memcg=/b,task=name,pid=1234,uid=0",
# logged just before it from Linux 4.19 on.  No oom_memcg: no cgroup limit, and
# with CONSTRAINT_NONE the whole host, not the memory nodes a process may use.
_OOM_KILL = re.compile(
    r"oom-kill:(?:.*?\boom_memcg=(?P<cgroup>.*?),task_memcg=)?"
    r".*\btask=(?P<name>.*),pid=(?P<pid>\d+)"
)


def oom_victim(message: str) -> Optional[OomVictim]:
    """Whom a kernel OOM line names as killed; None for the lines around it.

    "<name> invoked oom-killer" names the process that asked for memory, not
    the one killed for it.
    """
    m = _KILLED.search(message)
    if m:
        rss = sum(map(int, _RSS_KB.findall(message))) * 1024
        in_cgroup = message.startswith("Memory cgroup out of memory")
        return OomVictim(int(m[1]), m[2], rss, in_cgroup, None)
    m = _OOM_KILL.search(message)
    if m:
        cgroup = m["cgroup"]
        host_wide = cgroup is None and "constraint=CONSTRAINT_NONE," in message
        return OomVictim(
            int(m["pid"]), m["name"], 0, cgroup is not None, cgroup, host_wide
        )
    return None


class OomKill(NamedTuple):
    """A kill the kernel logged, from the one or two lines that name its victim."""

    ts: float
    victim: OomVictim
    line: str


# journald may stamp the lines of one kill late while memory is short.  A PID is
# not used again this soon.
_SAME_KILL_SECONDS = 60.0


def oom_kills(lines: Iterable[Tuple[float, str]]) -> List[OomKill]:
    """Every kill that *lines*, ``(ts, message)`` in time order, name."""
    kills: List[OomKill] = []
    latest: dict[int, int] = {}  # PID -> index of its last kill
    for ts, message in lines:
        victim = oom_victim(message)
        if victim is None:
            continue
        i = latest.get(victim.pid)
        if i is None or ts - kills[i].ts > _SAME_KILL_SECONDS:
            latest[victim.pid] = len(kills)
            kills.append(OomKill(ts, victim, message))
            continue
        first = kills[i].victim
        victim = victim._replace(
            rss=victim.rss or first.rss,
            cgroup_limit=victim.cgroup_limit or first.cgroup_limit,
            cgroup=victim.cgroup or first.cgroup,
            host_wide=victim.host_wide or first.host_wide,
        )
        kills[i] = OomKill(kills[i].ts, victim, message)
    return kills


def classify(message: str) -> Optional[str]:
    """Return the anomaly kind of a kernel log line, or None if it is benign."""
    for kind, _label, pattern in KINDS:
        if pattern.search(message):
            return kind
    return None


def parse_short_unix(text: str) -> Tuple[List[KernelEvent], Optional[str]]:
    """Parse ``journalctl -o short-unix --show-cursor`` output.

    Lines look like ``1730000000.123456 host kernel: <message>``; the final
    ``-- cursor: <c>`` line (if any) is returned so the next read can resume
    exactly after it.
    """
    events: List[KernelEvent] = []
    cursor: Optional[str] = None
    for line in text.splitlines():
        if line.startswith("-- cursor: "):
            cursor = line[len("-- cursor: ") :].strip()
            continue
        parts = line.split(maxsplit=2)
        if len(parts) < 3:
            continue
        try:
            ts = float(parts[0])
        except ValueError:
            continue
        message = parts[2]
        if message.startswith("kernel: "):
            message = message[len("kernel: ") :]
        kind = classify(message)
        if kind is not None:
            events.append(KernelEvent(ts, kind, message[:_MAX_MESSAGE]))
    return events, cursor


def read_events(
    *,
    since: Optional[float] = None,
    until: Optional[float] = None,
    after_cursor: Optional[str] = None,
) -> Tuple[Optional[List[KernelEvent]], Optional[str]]:
    """Read classified kernel events; return ``(events, cursor)``.

    *after_cursor* resumes exactly after a previous read (no duplicates);
    otherwise *since* (epoch seconds) bounds the start.  *until* bounds the
    end.  Times are passed as ``@epoch`` so the host's time zone cannot shift
    the range.  Earlier boots are included: ``-k`` would limit the read to the
    running boot and hide the lines logged before a reboot or a power loss.
    ``events`` is None when the journal cannot be read at all (no journalctl,
    no permission) or the read failed; the returned cursor is then *after_cursor*,
    still where the next read resumes.  :class:`CursorRejected` is raised when
    journalctl itself says it cannot seek to *after_cursor* (a failed read says
    nothing about the cursor).
    """
    args = ["journalctl", "_TRANSPORT=kernel", "-q", "--no-pager"]
    args += ["-o", "short-unix", "--show-cursor"]
    if after_cursor:
        args += ["--after-cursor", after_cursor]
    elif since is not None:
        args += ["--since", f"@{math.floor(since)}"]
    if until is not None:
        args += ["--until", f"@{math.ceil(until)}"]
    out, err = run_with_stderr(args)
    if out is None and after_cursor and _CURSOR_REJECTED in err:
        raise CursorRejected(after_cursor)
    # journalctl exits 0 with no output when it may not read the system journal.
    if out is None or (not out.strip() and not journal_readable()):
        return None, after_cursor
    events, cursor = parse_short_unix(out)
    return events, cursor or after_cursor


def cursor_exists(cursor: str) -> bool:
    """Whether the journal still holds the entry *cursor* names.

    ``--cursor`` starts at that entry, or at the next one when it is gone (the
    journal was vacuumed or rotated), and ``--show-cursor`` prints the cursor of
    the entry it shows: the one given, only when the entry is there.  A read that
    fails says nothing, so it is "no".
    """
    out, _err = run_with_stderr(
        ["journalctl", "_TRANSPORT=kernel", "-q", "--no-pager", "-o", "short-unix"]
        + ["--show-cursor", "--cursor", cursor, "-n", "1"]
    )
    return bool(out) and parse_short_unix(out)[1] == cursor


def journal_readable() -> bool:
    """Whether this process can read kernel messages from the journal."""
    out, _err = run_with_stderr(["journalctl", "-k", "-n", "1", "-q", "--no-pager"])
    return bool(out and out.strip())


def newest_cursor() -> Optional[str]:
    """Cursor of the newest kernel message; None when the journal is unreadable."""
    out, _err = run_with_stderr(
        ["journalctl", "_TRANSPORT=kernel", "-n", "1", "-q", "--no-pager"]
        + ["-o", "short-unix", "--show-cursor"]
    )
    return parse_short_unix(out)[1] if out else None
