"""Crash diagnostic rules.

- **OOM-KILL-01**: Report the processes the kernel's OOM lines in
  ``kernel_events`` name as killed, and suspect a program that disappeared
  during a memory crisis in ``sys_samples``.  The rule operates entirely on
  the recorded DB so it works offline without any privilege escalation.  An
  optional ``journalctl`` probe can elevate a suspicion to HIGH when an
  OOM-kill log line naming the PID is found.
- **UNCLEAN-SHUTDOWN-01**: Recording sessions that ended without a clean stop
  and were followed by a new boot (power loss, panic, hard reset).
- **SERVICE-RESTART-01**: systemd services in a crash/restart loop or failed.
- **KERNEL-ERROR-01**: Disk / filesystem / hardware errors from the kernel log.

OOM-KILL-01 design:

1. A recorded kernel line that names a victim is proof: each kill is a finding
   of its own with HIGH confidence, whatever the process samples hold.  The
   samples add what the line lacks (the script, how long it ran, the RSS) when
   the last scan before the kill has the PID.  Without one, the finding has the
   line's own name, PID and RSS: a process that started and died between two
   scans, or a recorder that was stopped or stalled.
2. Without a kernel line a program is judged as a whole, by its last process: a
   program that still runs, or whose process was replaced by another, has not
   lost a process to the OOM killer for all the samples can tell (a pool
   recycling its workers, a service restarted on purpose).  It is suspected
   (MEDIUM) when all of these hold:

   a. It vanished: a later scan of the same unbroken stretch of recording lacks
      it, and that stretch went on for more than ``gap_threshold_s``.  Programs
      that ran until the recorder stopped, the host shut down or the recording
      ended have not vanished.
   b. It was recorded for at least ``min_lifetime_s`` seconds, from its first
      process to the end of its last: a service restarted by hand whose new
      process dies after 3 minutes, or a crash loop whose last process dies, is
      not a short-lived helper.  The finding shows the last process's own
      lifetime and, when only the program's passed, the program's.
   c. ``sys_samples`` in ``[last_ts - 180s, last_ts + 60s]`` show a crisis:
      ``psi_mem_full10 >= 1.0``, 1 MiB swapped out in all, or
      ``mem_available < 5% of mem_total``.
   d. The RSS of its last sample is >= 1% of estimated total memory
      (``mem_used + mem_available`` from the nearest sys_sample).
   e. The kernel's count of OOM kills (``proc_counts.oom_kills``) rose between
      a minute before the last scan that saw it alive and the scan after the
      one that missed it, or was not recorded.  With the count unchanged the
      program ended for another reason, such as finishing its work.  A userspace
      OOM daemon kills without the kernel counting it: where one ran, the
      suspicion stays and names it.
3. ``max_findings`` in all: the kernel's kills first, the largest of each program
   before the second of any, so a crash loop does not hide another victim; then
   the suspicions by last RSS.  The first finding says how many kills were left
   out.
4. Optional journal probe: calls ``_read_oom_journal`` (monkeypatchable) and
   elevates a suspicion to HIGH when an OOM-kill log line names its PID.

Design doc reference: procdiag_extension_proposal.md EXT-01 / OOM-KILL-01.
"""

from __future__ import annotations

import bisect
import itertools
import math
import sqlite3
from collections import Counter
from operator import itemgetter
from typing import TYPE_CHECKING, NamedTuple, Optional

from .. import kernlog
from ..core import (
    Capability,
    Confidence,
    Finding,
    MiB,
    Rule,
    Severity,
    Window,
    register,
)
from .trend import proc_label, script_label

if TYPE_CHECKING:
    from ..storage import ProcIdentity, Storage

# ---------------------------------------------------------------------------
# Journal helper (extracted for monkeypatching in tests)
# ---------------------------------------------------------------------------


def _read_oom_journal(since: float, until: float) -> list[str]:
    """Return OOM-kill kernel log messages between *since* and *until*.

    Returns an empty list — without raising — if journalctl is absent, the
    caller lacks permission, or the subprocess times out.  This keeps
    OOM-KILL-01 silent rather than crashing when journal access is unavailable.
    """
    events, _cursor = kernlog.read_events(since=since, until=until)
    return [e.message for e in events or [] if e.kind == "oom"]


# ---------------------------------------------------------------------------
# OOM-KILL-01 Rule
# ---------------------------------------------------------------------------


class _ProcessSpan(NamedTuple):
    """The first and last sample of one process in the window."""

    proc_id: int
    pid: int
    first_ts: float
    last_ts: float


class _Suspect(NamedTuple):
    """A program that disappeared as one killed for memory would.

    ``span`` is its last process, ``missed_at`` the first scan without it;
    ``program_lifetime`` runs from the first sample of the program.
    """

    span: _ProcessSpan
    missed_at: float
    program_lifetime: float
    mem_total: int
    crisis: dict


class _Scans(NamedTuple):
    """What the process scans of the window saw."""

    spans: dict[tuple[int, int], _ProcessSpan]  # by (proc_id, pid)
    times: list[float]  # of every scan
    # (last system sample, start of what follows) of each interruption: a hole in
    # the recording, or a new recording session after a shorter one.
    breaks: list[tuple[float, float]]

    def unbroken_until(self, ts: float, end: float) -> float:
        """Where the stretch of recording that *ts* is in ends, at most *end*."""
        return min((stop for stop, resumed in self.breaks if resumed > ts), default=end)

    def next_after(self, ts: float) -> Optional[float]:
        i = bisect.bisect_right(self.times, ts)
        return self.times[i] if i < len(self.times) else None


def _recorded_kills(store: "Storage", window: Window) -> list[kernlog.OomKill]:
    """Every kill the recorded kernel lines name, oldest first."""
    if not store.has_table("kernel_events"):
        return []
    return kernlog.oom_kills(
        (row["ts"], row["message"])
        for row in store.rows(
            "kernel_events",
            since=window.start_ts,
            until=store.events_end(window.end_ts),
            where="kind = 'oom'",
        )
    )


def _scans(store: "Storage", window: Window, sys_rows: list) -> _Scans:
    """Every process sampled in *window*, and when the scans were.

    ``GROUP BY proc_id, pid`` would sort every sample of the window.  Grouped
    by ``ts``, the order of the primary key, nothing is sorted.
    """
    seen: dict[str, list[float]] = {}  # "proc_id pid" -> [first ts, last ts]
    times: list[float] = []
    listed, running = None, set()
    for ts, now_listed in store.conn.execute(
        "SELECT ts, group_concat(proc_id || ' ' || pid) FROM proc_samples "
        "WHERE ts >= ? AND ts <= ? GROUP BY ts ORDER BY ts",
        (window.start_ts, window.end_ts),
    ):
        if now_listed != listed:
            now_running = set(now_listed.split(","))
            for process in running - now_running:
                seen[process][1] = times[-1]
            for process in now_running - running:
                seen.setdefault(process, [ts, ts])
            listed, running = now_listed, now_running
        times.append(ts)
    for process in running:
        seen[process][1] = times[-1]
    spans = [
        _ProcessSpan(*map(int, process.split()), first_ts, last_ts)
        for process, (first_ts, last_ts) in seen.items()
    ]
    breaks = list(window.holes)
    for session in store.sessions():
        i = bisect.bisect_left(sys_rows, session["started_ts"], key=itemgetter("ts"))
        if 0 < i < len(sys_rows):
            breaks.append((sys_rows[i - 1]["ts"], session["started_ts"]))
    return _Scans({(s.proc_id, s.pid): s for s in sorted(spans)}, times, breaks)


def _last_rss(
    store: "Storage", spans: list[_ProcessSpan]
) -> dict[tuple[int, int], tuple[int, float]]:
    """RSS and time of each process's last sample that has an RSS, by
    ``(proc_id, pid)``.

    A zombie has none, so that is when the process was last seen alive.  One
    that never had an RSS (a kernel thread) is left out.
    """
    found: dict[tuple[int, int], tuple[int, float]] = {}
    without: list[_ProcessSpan] = []
    for span in spans:
        row = store.conn.execute(
            "SELECT rss FROM proc_samples WHERE ts = ? AND proc_id = ? AND pid = ?",
            (span.last_ts, span.proc_id, span.pid),
        ).fetchone()
        if row["rss"] is not None and row["rss"] > 0:
            found[span.proc_id, span.pid] = int(row["rss"]), span.last_ts
        else:
            without.append(span)
    if without:
        # One pass over the table for all of them.  A search back in time for
        # each would read it all again for every kernel thread.
        wanted = ", ".join(f"({span.proc_id}, {span.pid})" for span in without)
        for proc_id, pid, ts, rss in store.conn.execute(
            # SQLite takes the bare rss from the row that has the MAX(ts).  The
            # index holds no rss, so going through it is slower than the table.
            "SELECT proc_id, pid, MAX(ts), rss FROM proc_samples NOT INDEXED "
            f"WHERE ts <= ? AND (proc_id, pid) IN (VALUES {wanted}) AND rss > 0 "
            "GROUP BY proc_id, pid",
            (max(span.last_ts for span in without),),
        ):
            found[proc_id, pid] = int(rss), ts
    return found


# Programs that kill for memory themselves, before the kernel has to.
_OOM_DAEMONS = frozenset({"systemd-oomd", "earlyoom", "nohang", "oomd"})


# How long a killed process may still look alive: a large one takes a while to
# give its memory back when the host is short of it.
_DYING_SECONDS = 60.0


def _kernel_killed_none(
    store: "Storage", scans: _Scans, suspect: _Suspect, alive_ts: float
) -> bool:
    """Whether the kernel's own count rules out that it killed *suspect*.

    *alive_ts* is the last scan that saw it alive.  The count is read as a scan
    starts, so the scan that missed the process may have read it just before the
    kill: the next one decides.  False when the count was not recorded on both
    sides, in one stretch of recording (the count starts anew at each boot).
    """
    i = bisect.bisect_right(scans.times, alive_ts - _DYING_SECONDS)
    after = scans.next_after(suspect.missed_at)
    if i == 0 or after is None or not store.has_column("proc_counts", "oom_kills"):
        return False
    before = scans.times[i - 1]
    if scans.unbroken_until(before, after) < after:
        return False
    count = {
        ts: next(
            (r["oom_kills"] for r in store.rows("proc_counts", since=ts, until=ts)),
            None,
        )
        for ts in (before, after)
    }
    return count[before] is not None and count[before] == count[after]


@register
class OomKillRule(Rule):
    """Report the kernel's recorded OOM kills and suspect unrecorded ones.

    A recorded kernel OOM line naming a victim is a finding by itself, with
    what the process samples add to it.  Without one, the program must have
    vanished while the recording went on, have no process left, have been
    recorded for ``min_lifetime_s``, and ``sys_samples`` must show
    memory-crisis indicators around the disappearance of its last process.
    The kernel's count of its kills, when it was recorded, must have risen.

    An optional ``journalctl`` probe (``_read_oom_journal``) can elevate
    such a suspicion from MEDIUM to HIGH when an OOM-kill log line names its
    PID.  The probe is silent when journalctl is unavailable.

    Note on mem_total approximation: total physical memory is estimated as
    ``mem_used + mem_available`` from the nearest ``sys_sample``.  This
    excludes memory used by the kernel's slab cache that is not reported as
    either "used" or "available" in some kernel versions, so the threshold
    check (RSS >= 1% of mem_total) may be slightly conservative.
    """

    rule_id = "OOM-KILL-01"
    category = "crash"
    title = "OOM Killerによるプロセス強制終了"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0  # instantaneous — runs on any recording length
    requires_rows = ("proc_samples", "sys_samples")
    what = (
        "記録したカーネルログの OOM の行 (Killed process <PID> / pid=<PID>) が"
        "名指ししたプロセスは、プロセスの記録に無くても、再起動されていても、すべて OOM kill とする。"
        "その行が無いときはプログラムごとに見て、プロセスが 1 つも残っておらず、"
        "プログラムが最初の記録から 10 分以上動いていれば (最後のプロセスが 10 分に"
        "満たなくても)、最後のプロセスの消滅タイミングと sys_samples のメモリ危機指標"
        "(psi_mem_full10 / 1 MiB 以上の swap_out / mem_available 急減)の相関で"
        "OOM kill を検出する。記録が止まるまで動いていたプログラムは、消えたとは見ない。"
        "カーネルが数えた強制終了の累計 (/proc/vmstat の oom_kill) がその前後で"
        "増えていなければ、ほかの理由で終わったとみなして出さない"
        " (systemd-oomd などが動いていたときは、その可能性として出す)"
    )
    why = (
        "OOM Killer はカーネルが物理メモリを使い果たしたときに起動し、"
        "スコアが高いプロセスを強制終了する。"
        "プロセスの突然消滅と直前の PSI 全停止・swap_out 急増は"
        "OOM kill の決定論的証拠となる"
    )
    manual_commands = [
        "journalctl -k -b all | grep -i oom",
        "dmesg | grep -i oom",
        "dmesg | grep -i 'killed process'",
        "cat /proc/sys/vm/overcommit_memory",
    ]

    # How long (seconds) the recording must have gone on after the last
    # proc_sample: programs that end in a shutdown go just before the recorder.
    gap_threshold_s: float = 60.0
    # Minimum lifetime (seconds) a process must have been recorded before we
    # consider it a candidate.  Excludes short-lived helper processes.
    min_lifetime_s: float = 600.0
    # Minimum RSS as a fraction of total memory for a process to be considered
    # a significant memory consumer.
    min_rss_fraction: float = 0.01
    # Width (seconds) of the memory-crisis correlation window.
    crisis_window_before_s: float = 180.0
    crisis_window_after_s: float = 60.0
    # PSI full-stall threshold that signals a memory crisis.
    psi_mem_full_threshold: float = 1.0
    # Swap-out in the correlation window that signals one (a stray page is not).
    min_swap_out_bytes: int = MiB
    # mem_available fraction below which the system is considered in a
    # low-memory crisis.
    mem_avail_fraction: float = 0.05
    # Maximum number of findings to emit: recorded kills, then suspicions.
    max_findings: int = 5
    positive_tunables = ("max_findings",)

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run OOM-KILL-01 against the observation window."""
        sys_rows = store.rows(
            "sys_samples",
            since=window.start_ts,
            until=window.end_ts,
        )
        if not sys_rows:
            return []
        kills = _recorded_kills(store, window)
        # Reading every process sample is the expensive part, and only a crisis
        # or a kernel line can make one of them a finding.
        largest_total = max(self._estimate_mem_total(row) or 0 for row in sys_rows)
        if not kills and not self._find_crisis_indicator(
            sys_rows, window.start_ts, window.end_ts, largest_total
        ):
            return []

        scans = _scans(store, window, sys_rows)
        identities = store.proc_identities()
        shown = self._most_telling(kills)
        findings = [
            self._kill_finding(store, kill, scans, sys_rows, identities, window)
            for kill in shown
        ]
        if len(kills) > len(shown):
            omitted = len(kills) - len(shown)
            findings[0].evidence["kills_not_shown"] = omitted
            findings[0].summary += f"。カーネルはほかに {omitted} 件の強制終了を記録"

        suspects = self._suspects(scans, kills, sys_rows, window)
        last_rss = _last_rss(store, [s.span for s in suspects])
        ran = {identities[p].name for p, _pid in scans.spans if p in identities}
        daemon = min(ran & _OOM_DAEMONS, default=None)
        suspicions = []
        for suspect in suspects:
            rss, alive_ts = last_rss.get(
                (suspect.span.proc_id, suspect.span.pid), (0, suspect.span.last_ts)
            )
            # --- Condition d: process was a significant memory consumer ---
            if rss < suspect.mem_total * self.min_rss_fraction:
                continue
            # --- Condition e: the kernel may have killed it, or a daemon ---
            not_the_kernel = _kernel_killed_none(store, scans, suspect, alive_ts)
            if not_the_kernel and daemon is None:
                continue
            identity = identities.get(suspect.span.proc_id)
            finding = self._suspicion(suspect, rss, identity, window)
            if not_the_kernel:
                finding.evidence["oom_daemon"] = daemon
            suspicions.append(finding)
        suspicions.sort(key=lambda f: f.evidence["last_rss_bytes"], reverse=True)
        suspicions = suspicions[: self.max_findings - len(findings)]
        for finding in suspicions:
            if "oom_daemon" not in finding.evidence:
                self._try_elevate_confidence(finding)
        return findings + suspicions

    def _most_telling(self, kills: list[kernlog.OomKill]) -> list[kernlog.OomKill]:
        """At most ``max_findings`` of *kills*, the largest of each program first."""
        nth: Counter = Counter()
        ranked = []
        for kill in sorted(kills, key=lambda k: (k.victim.rss, k.ts), reverse=True):
            program = (kill.victim.name, kill.victim.cgroup)
            ranked.append((nth[program], kill))
            nth[program] += 1
        ranked.sort(key=itemgetter(0))
        return [kill for _, kill in ranked[: self.max_findings]]

    def _suspects(
        self,
        scans: _Scans,
        kills: list[kernlog.OomKill],
        sys_rows: list,
        window: Window,
    ) -> list[_Suspect]:
        """The programs that may have been killed unrecorded, whatever their size."""
        killed_at: dict[int, list[float]] = {}
        for kill in kills:
            killed_at.setdefault(kill.victim.pid, []).append(kill.ts)

        # A process that was replaced by another of its program was not, for all
        # we know, killed.  The program's span from its first process, not that
        # process's own lifetime, tells a short-lived helper from a service.
        by_program: dict[int, list[_ProcessSpan]] = {}
        for span in scans.spans.values():
            by_program.setdefault(span.proc_id, []).append(span)
        suspects: list[_Suspect] = []
        for processes in by_program.values():
            span = max(processes, key=lambda span: span.last_ts)
            last_ts = span.last_ts

            # --- Condition a: recording continued after it disappeared ---
            missed_at = scans.next_after(last_ts)
            recorded_until = scans.unbroken_until(last_ts, window.end_ts)
            if (
                missed_at is None
                or missed_at > recorded_until
                or recorded_until - last_ts <= self.gap_threshold_s
            ):
                continue

            # --- The kernel's line already made it a finding ---
            until = max(missed_at, last_ts + self.crisis_window_after_s)
            if any(span.first_ts <= ts <= until for ts in killed_at.get(span.pid, ())):
                continue

            # --- Condition b: not a short-lived helper ---
            program_lifetime = last_ts - min(span.first_ts for span in processes)
            if program_lifetime < self.min_lifetime_s:
                continue

            # --- Condition c: memory crisis correlated with disappearance ---
            mem_total, crisis = self._memory_around(last_ts, sys_rows)
            if mem_total and crisis:
                suspects.append(
                    _Suspect(
                        span,
                        missed_at,
                        program_lifetime,
                        mem_total,
                        crisis,
                    )
                )
        return suspects

    def _kill_finding(
        self,
        store: "Storage",
        kill: kernlog.OomKill,
        scans: _Scans,
        sys_rows: list,
        identities: dict[int, "ProcIdentity"],
        window: Window,
    ) -> Finding:
        victim = kill.victim
        span, rss = self._victims_sample(store, kill, scans, window)
        identity = identities.get(span.proc_id) if span else None
        mem_total, crisis = self._memory_around(kill.ts, sys_rows)
        evidence = self._evidence(
            identity.name if identity else victim.name,
            victim.pid,
            span,
            identity,
            rss or victim.rss,
            mem_total,
            # A cgroup at its limit says nothing about the memory of the host.
            None if victim.cgroup_limit else crisis,
            window,
        )
        evidence["killed_at"] = kill.ts
        evidence["kernel_line"] = kill.line
        evidence["cgroup_limit"] = victim.cgroup_limit
        evidence["cgroup"] = victim.cgroup

        cause = ""
        if victim.cgroup_limit:
            cgroup = (victim.cgroup or "").rsplit("/", 1)[-1]
            cause = f"{cgroup or 'コンテナやサービス'} のメモリ上限 (cgroup) のため、"
        size = evidence["last_rss_mb"]
        return Finding(
            rule_id=self.rule_id,
            severity=Severity.WARNING,
            subject=evidence["process_name"],
            summary=(
                f"OOM Kill: {self._label(evidence)} が{cause}"
                "カーネルに強制終了されました"
                f" (最終 RSS {f'{size:.1f} MB' if size else '不明'}, "
                + (
                    f"生存 {evidence['lifetime_minutes']}分)"
                    if span
                    else "プロセスの記録なし)"
                )
            ),
            evidence=evidence,
            detected_at=(span.first_ts if span else kill.ts, kill.ts),
            confidence=Confidence.HIGH,
        )

    def _suspicion(
        self,
        suspect: _Suspect,
        last_rss: int,
        identity: Optional["ProcIdentity"],
        window: Window,
    ) -> Finding:
        span = suspect.span
        name = identity.name if identity else f"proc_{span.proc_id}"
        evidence = self._evidence(
            name,
            span.pid,
            span,
            identity,
            last_rss,
            suspect.mem_total,
            suspect.crisis,
            window,
        )
        program_span = ""
        if span.last_ts - span.first_ts < self.min_lifetime_s:
            program_minutes = round(suspect.program_lifetime / 60.0, 1)
            evidence["program_lifetime_minutes"] = program_minutes
            program_span = f" 同じプログラムの最初のプロセスから {program_minutes}分,"
        return Finding(
            rule_id=self.rule_id,
            severity=Severity.WARNING,
            subject=name,
            summary=(
                f"OOM Kill 疑い: {self._label(evidence)} が消滅"
                f" (最終 RSS {evidence['last_rss_mb']:.1f} MB,"
                f" 生存 {evidence['lifetime_minutes']}分,{program_span}"
                f" 危機指標: {evidence['crisis_indicator']}={evidence['crisis_value']})"
            ),
            evidence=evidence,
            detected_at=(span.first_ts, span.last_ts),
            confidence=Confidence.MEDIUM,
        )

    @staticmethod
    def _label(evidence: dict) -> str:
        return proc_label(evidence["process_name"], evidence["script"], evidence["pid"])

    def _evidence(
        self,
        name: str,
        pid: int,
        span: Optional[_ProcessSpan],
        identity: Optional["ProcIdentity"],
        rss: int,
        mem_total: Optional[int],
        crisis: Optional[dict],
        window: Window,
    ) -> dict:
        """What both kinds of finding hold; None for what no sample tells."""
        return {
            "proc_id": span.proc_id if span else None,
            "process_name": name,
            "pid": pid,
            "script": script_label(identity.cmdline) if identity else None,
            "last_seen": span.last_ts if span else None,
            "last_rss_bytes": rss,
            "last_rss_mb": round(rss / MiB, 1),
            "mem_total_mb": round(mem_total / MiB, 1) if mem_total else None,
            "lifetime_minutes": (
                round((span.last_ts - span.first_ts) / 60.0, 1) if span else None
            ),
            "min_lifetime_minutes": round(self.min_lifetime_s / 60.0, 1),
            "gap_to_window_end_s": (
                round(window.end_ts - span.last_ts, 1) if span else None
            ),
            "crisis_indicator": crisis["type"] if crisis else None,
            "crisis_value": crisis["value"] if crisis else None,
            "crisis_ts": crisis["ts"] if crisis else None,
        }

    def _victims_sample(
        self, store: "Storage", kill: kernlog.OomKill, scans: _Scans, window: Window
    ) -> tuple[Optional[_ProcessSpan], int]:
        """The killed process up to its last sample before the kill, and its RSS.

        The scan just before the kill has it.  The line may be stamped late, so
        any scan of ``crisis_window_after_s`` before it will do.  ``(None, 0)``
        when they do not have the PID: another process may have used it before.
        """
        i = bisect.bisect_right(scans.times, kill.ts)
        if i == 0:
            return None, 0
        since = kill.ts - self.crisis_window_after_s
        last_scan = scans.times[i - 1]
        if scans.unbroken_until(last_scan, kill.ts) >= kill.ts:
            since = min(since, last_scan)
        rows = store.conn.execute(
            "SELECT ts, proc_id, rss FROM proc_samples "
            "WHERE ts >= ? AND ts <= ? AND pid = ? ORDER BY ts DESC",
            (
                max(since, window.start_ts),
                min(kill.ts, window.end_ts),
                kill.victim.pid,
            ),
        ).fetchall()
        if not rows:
            return None, 0
        proc_id = rows[0]["proc_id"]
        rss = next((r["rss"] for r in rows if r["proc_id"] == proc_id and r["rss"]), 0)
        span = scans.spans[proc_id, kill.victim.pid]
        return span._replace(last_ts=rows[0]["ts"]), int(rss)

    def _memory_around(
        self, ts: float, sys_rows: list
    ) -> tuple[Optional[int], Optional[dict]]:
        """The host's memory at *ts*, and the crisis there was around it."""
        mem_total = self._estimate_mem_total(self._nearest_sys_sample(ts, sys_rows))
        if not mem_total:
            return None, None
        return mem_total, self._find_crisis_indicator(
            sys_rows,
            ts - self.crisis_window_before_s,
            ts + self.crisis_window_after_s,
            mem_total,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _nearest_sys_sample(
        self,
        ts: float,
        sys_rows: list,
    ):
        """Return the sys_sample row closest to *ts*."""
        # Binary-search for the closest timestamp.
        idx = bisect.bisect_left(sys_rows, ts, key=itemgetter("ts"))
        if idx == 0:
            return sys_rows[0]
        if idx >= len(sys_rows):
            return sys_rows[-1]
        # Compare the two neighbours.
        before = sys_rows[idx - 1]
        after = sys_rows[idx]
        if abs(after["ts"] - ts) < abs(before["ts"] - ts):
            return after
        return before

    def _estimate_mem_total(self, sys_row) -> int | None:
        """Estimate total physical memory from a sys_sample row.

        Uses ``mem_used + mem_available`` as an approximation.  This may
        undercount memory held in kernel slab caches that is reclaimable but
        not reported as ``mem_available`` on some older kernels.  The estimate
        is documented as approximate; the 1% threshold provides enough margin
        that the approximation error is not significant.
        """
        mem_used = sys_row["mem_used"]
        mem_avail = sys_row["mem_available"]
        if mem_used is None or mem_avail is None:
            return None
        return int(mem_used) + int(mem_avail)

    def _find_crisis_indicator(
        self,
        sys_rows: list,
        crisis_start: float,
        crisis_end: float,
        mem_total: int,
    ) -> dict | None:
        """Return the first memory-crisis indicator in the crisis window, or None.

        Checks (in order):
        1. psi_mem_full10 >= threshold
        2. swap_out adds up to min_swap_out_bytes since the window's start
        3. mem_available < 5% of mem_total
        """
        threshold_5pct = mem_total * self.mem_avail_fraction
        swapped_out = 0
        first = bisect.bisect_left(sys_rows, crisis_start, key=itemgetter("ts"))
        for row in itertools.islice(sys_rows, first, None):
            ts = row["ts"]
            if ts > crisis_end:
                break
            # Criterion 1: PSI full stall.
            psi = row["psi_mem_full10"]
            if psi is not None and psi >= self.psi_mem_full_threshold:
                return {"type": "psi_mem_full10", "value": round(psi, 2), "ts": ts}
            # Criterion 2: swap_out activity.
            swapped_out += int(row["swap_out"] or 0)
            if swapped_out >= self.min_swap_out_bytes:
                return {"type": "swap_out", "value": swapped_out, "ts": ts}
            # Criterion 3: mem_available critically low.
            mem_avail = row["mem_available"]
            if mem_avail is not None and int(mem_avail) < threshold_5pct:
                return {
                    "type": "mem_available_low",
                    "value": int(mem_avail),
                    "ts": ts,
                }
        return None

    def _try_elevate_confidence(self, finding: Finding) -> None:
        """Attempt to elevate *finding* confidence to HIGH via journalctl.

        Calls ``_read_oom_journal`` (monkeypatchable module function) and
        searches for an OOM-kill log line that names the last-seen PID.  The
        name is not enough: another process of the same name may be the victim.
        Silently leaves confidence at MEDIUM on any failure, including if
        the caller-supplied function raises an exception (the defence-in-depth
        guard here mirrors the engine's per-rule try/except).
        """
        last_ts = finding.evidence.get("last_seen", 0.0)

        try:
            # Query journal for lines around the disappearance time.
            journal_lines = _read_oom_journal(
                last_ts - self.crisis_window_before_s,
                last_ts + self.crisis_window_after_s,
            )
        except Exception:
            # Any exception from the journal probe is silenced; confidence stays MEDIUM.
            return

        if not journal_lines:
            return

        for line in journal_lines:
            victim = kernlog.oom_victim(line)
            if victim is not None and victim.pid == finding.evidence["pid"]:
                finding.confidence = Confidence.HIGH
                finding.evidence["journal_line"] = line
                return

        # If we got OOM lines but none names this process,
        # still store the first line as corroborating evidence but keep MEDIUM.
        finding.evidence["journal_line_unmatched"] = journal_lines[0]


# ---------------------------------------------------------------------------
# UNCLEAN-SHUTDOWN-01
# ---------------------------------------------------------------------------


@register
class UncleanShutdownRule(Rule):
    """Detect reboots / power losses that happened while recording.

    Each ``procdiag record`` run opens a ``sessions`` row, refreshes its
    ``last_alive_ts`` every flush and sets ``stopped_ts`` on a clean stop.  An
    orderly OS shutdown sends SIGTERM to the recorder first, so a session that
    was never stopped and is followed by a session on a *different* boot means
    the host went down without shutting down: power loss, kernel panic, hard
    reset or a hardware watchdog.  Unstopped sessions on the *same* boot mean
    the recorder process itself was killed (``kill -9``, OOM killer) — reported
    separately at INFO because the host stayed up.
    """

    rule_id = "UNCLEAN-SHUTDOWN-01"
    category = "crash"
    title = "予期しない再起動・電源断"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0
    requires_schema = ("sessions",)
    requires_observed = (Capability.SESSIONS,)
    what = (
        "記録セッションの履歴 (sessions) で、正常停止せずに次の起動 (boot) へ"
        "移ったセッションを検出する"
    )
    why = (
        "OS の正常なシャットダウンでは記録プロセスに SIGTERM が届き停止が記録される。"
        "停止記録がないまま再起動していれば、電源断・カーネルパニック等による異常停止である"
    )
    manual_commands = [
        "journalctl --list-boots",
        "journalctl -b -1 -e",
        "last -x | head -20",
    ]

    # Boot times are derived from the uptime clock and jitter by a few
    # seconds between reads; a larger difference is a different boot.
    boot_tolerance_s: float = 120.0

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run UNCLEAN-SHUTDOWN-01 against the observation window."""
        sessions = store.sessions()
        host_down: list[dict] = []
        recorder_killed: list[dict] = []
        for prev, nxt in zip(sessions, sessions[1:]):
            if prev["stopped_ts"] is not None:
                continue  # clean stop
            # The first sample comes a moment after the session opens, so a window
            # that begins with the session begins after its start.
            started = nxt["started_ts"]
            if started > window.end_ts or (
                started < window.start_ts
                and store.system_bounds(started, before=window.start_ts)
            ):
                continue
            event = {
                "last_alive": prev["last_alive_ts"] or prev["started_ts"],
                "next_boot": nxt["boot_time"],
                "restarted_at": nxt["started_ts"],
            }
            new_boot = abs((nxt["boot_time"] or 0.0) - (prev["boot_time"] or 0.0))
            if new_boot > self.boot_tolerance_s:
                host_down.append(event)
            else:
                recorder_killed.append(event)

        findings = []
        if host_down:
            n = len(host_down)
            findings.append(
                self._finding(
                    host_down,
                    severity=Severity.WARNING,
                    subject="host",
                    summary=f"記録中に正常な停止処理なしでホストが再起動 ({n} 回)"
                    " — 電源断・カーネルパニック・強制リセットの疑い",
                    confidence=Confidence.HIGH,
                    kind="host_down",
                )
            )
        if recorder_killed:
            n = len(recorder_killed)
            findings.append(
                self._finding(
                    recorder_killed,
                    severity=Severity.INFO,
                    subject="procdiag",
                    summary=f"記録プロセスが停止処理なしで終了 ({n} 回、ホストは稼働継続)",
                    confidence=Confidence.MEDIUM,
                    kind="recorder_killed",
                )
            )
        return findings

    def _finding(
        self,
        events: list[dict],
        *,
        severity: Severity,
        subject: str,
        summary: str,
        confidence: Confidence,
        kind: str,
    ) -> Finding:
        return Finding(
            rule_id=self.rule_id,
            severity=severity,
            subject=subject,
            summary=summary,
            evidence={"kind": kind, "count": len(events), "events": events},
            detected_at=(events[0]["last_alive"], events[-1]["restarted_at"]),
            confidence=confidence,
        )


# ---------------------------------------------------------------------------
# SERVICE-RESTART-01
# ---------------------------------------------------------------------------


@register
class ServiceRestartRule(Rule):
    """Detect crash-looping or failed systemd services.

    Restarts within any one hour at or above ``loop_restarts_per_hour`` are a
    crash loop (CRITICAL); ``warn_restarts`` in the window, a failed
    transition, or a unit already failed when recording started is a WARNING.
    So is one that failed before the window and still was at the end of it.
    Restarts the recorder could not tell from restarts after a clean exit
    (``restart_maybe_clean``) still count, at MEDIUM confidence.  Restarts
    known to follow a clean exit (``restart_clean``) never make a crash loop:
    ``warn_restarts`` of them is a LOW-confidence WARNING.
    """

    rule_id = "SERVICE-RESTART-01"
    category = "crash"
    title = "サービスの再起動ループ・failed"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0
    requires_schema = ("service_events",)
    requires_observed = (Capability.SYSTEMD,)
    what = "systemd の自動再起動回数 (NRestarts) の増加と failed 遷移をユニットごとに集計する"
    why = (
        "クラッシュ→自動再起動を繰り返すサービスは、その時点では active に見えるため"
        "見落とされやすい。再起動の回数と頻度で異常を判断する"
    )
    manual_commands = [
        "systemctl status <unit>",
        "journalctl -u <unit> -n 100 --no-pager",
        "systemctl show -p NRestarts,Result,ExecMainStatus <unit>",
    ]

    warn_restarts: int = 3
    loop_restarts_per_hour: int = 3

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run SERVICE-RESTART-01 against the observation window."""
        rows = store.rows(
            "service_events",
            since=window.start_ts,
            until=store.events_end(window.end_ts),
            where="kind NOT IN ('still_failed', 'failed_cleared')",
        )

        by_unit: dict[str, list] = {}
        for row in rows:
            by_unit.setdefault(row["unit"], []).append(row)
        still_failed = {
            unit: row
            for unit, row in _last_failed_events(store, window).items()
            if row["kind"] == "still_failed" and row["ts"] >= window.start_ts
        }
        for unit, row in still_failed.items():
            by_unit.setdefault(unit, []).append(row)

        findings: list[Finding] = []
        for unit, events in by_unit.items():
            n_maybe_clean = sum(
                r["n_restarts"] or 0
                for r in events
                if r["kind"] == "restart_maybe_clean"
            )
            n_clean = sum(
                r["n_restarts"] or 0 for r in events if r["kind"] == "restart_clean"
            )
            restarts = [
                (r["ts"], r["n_restarts"] or 0)
                for r in events
                if r["kind"] in ("restart", "restart_maybe_clean")
            ]
            n_restarts = sum(n for _, n in restarts)
            n_failed = sum(1 for r in events if r["kind"] == "failed")
            failed_at_start = any(r["kind"] == "failed_at_start" for r in events)
            peak = _max_in_hour(restarts)
            looping = peak >= self.loop_restarts_per_hour
            abnormal = (
                looping
                or n_restarts >= self.warn_restarts
                or n_failed > 0
                or failed_at_start
                or unit in still_failed
            )
            if not (abnormal or n_clean >= self.warn_restarts):
                continue
            if not abnormal:
                confidence = Confidence.LOW
            elif n_maybe_clean:
                confidence = Confidence.MEDIUM
            else:
                confidence = Confidence.HIGH

            results = sorted({r["result"] for r in events if r["result"]} - {"success"})
            parts = []
            if n_restarts:
                parts.append(f"自動再起動 {n_restarts} 回 (1時間あたり最大 {peak} 回)")
            if n_maybe_clean:
                parts.append(f"うち {n_maybe_clean} 回は正常終了後の可能性あり")
            if n_clean:
                parts.append(f"正常終了後の自動再起動 {n_clean} 回")
            if n_failed:
                parts.append(f"failed {n_failed} 回")
            if failed_at_start:
                parts.append("記録開始時点で既に failed")
            if unit in still_failed and not (n_failed or failed_at_start):
                parts.append("期間の前から failed のまま")
            reason = f" — 原因: {', '.join(results)}" if results else ""
            findings.append(
                Finding(
                    rule_id=self.rule_id,
                    severity=Severity.CRITICAL if looping else Severity.WARNING,
                    subject=unit,
                    summary=f"{unit}: {'、'.join(parts)}{reason}",
                    evidence={
                        "unit": unit,
                        "restarts": n_restarts,
                        "max_restarts_per_hour": peak,
                        "restarts_maybe_clean": n_maybe_clean,
                        "restarts_clean": n_clean,
                        "failed_count": n_failed,
                        "failed_at_start": failed_at_start,
                        "still_failed": unit in still_failed,
                        "results": results,
                        "crash_loop": looping,
                        "first_ts": events[0]["ts"],
                        "last_ts": events[-1]["ts"],
                    },
                    detected_at=(events[0]["ts"], events[-1]["ts"]),
                    confidence=confidence,
                )
            )
        return findings

    def coverage_notes(self, store: "Storage", window: Window) -> tuple[str, ...]:
        """The units that failed before *window*, with no word of them since.

        procdiag 0.7 and older recorded the change to failed, not its end.
        """
        units = [
            unit
            for unit, row in _last_failed_events(store, window).items()
            if row["kind"] != "failed_cleared" and row["ts"] < window.start_ts
        ]
        if not units:
            return ()
        return (
            f"{self.rule_id}: 診断した期間より前に failed になったユニットが、その後"
            "どうなったかは記録にありません (0.7.0 以前の procdiag は failed の終わりを"
            "記録していません)。`systemctl --failed` で確かめてください: "
            + "、".join(units),
        )


def _last_failed_events(store: "Storage", window: Window) -> dict[str, sqlite3.Row]:
    """Each unit's last event about being failed, up to the end of *window*.

    Only those of the recorder that ran then: it looked at every unit when it
    started, and what an earlier one saw last may have ended in between.
    """
    started = [
        s["started_ts"] for s in store.sessions() if s["started_ts"] <= window.end_ts
    ]
    # SQLite takes the other columns from the row with the MAX().
    rows = store.conn.execute(
        "SELECT unit, kind, n_restarts, result, MAX(ts) AS ts FROM service_events"
        " WHERE kind IN ('failed_at_start', 'failed', 'still_failed', 'failed_cleared')"
        " AND ts BETWEEN ? AND ? GROUP BY unit",
        (max(started, default=-math.inf), store.events_end(window.end_ts)),
    )
    return {row["unit"]: row for row in rows}


def _max_in_hour(restarts: list[tuple[float, int]]) -> int:
    """Largest number of restarts falling inside any 1-hour span."""
    best = 0
    for i, (start, _) in enumerate(restarts):
        best = max(best, sum(n for ts, n in restarts[i:] if ts - start <= 3600.0))
    return best


# ---------------------------------------------------------------------------
# KERNEL-ERROR-01
# ---------------------------------------------------------------------------

# Severity per kernel-log anomaly kind (``oom`` is OOM-KILL-01's business).
# ``procdiag snapshot`` grades its 24-hour kernel-log check with the same map.
KERNEL_SEVERITY = {
    "fs_error": Severity.CRITICAL,
    "io_error": Severity.CRITICAL,
    "mce": Severity.CRITICAL,
    "hung_task": Severity.WARNING,
    "segfault": Severity.WARNING,
    "usb_disconnect": Severity.WARNING,
    "thermal": Severity.INFO,
}


@register
class KernelErrorRule(Rule):
    """Report disk, filesystem, hardware and stability errors from the kernel log.

    Reads ``kernel_events`` recorded by the kernel-log sampler and emits one
    finding per anomaly kind, with the count, the time span and a few sample
    messages.  OOM lines are left to OOM-KILL-01.
    """

    rule_id = "KERNEL-ERROR-01"
    category = "crash"
    title = "カーネルが記録した異常"
    default_severity = Severity.WARNING
    min_observation_hours = 0.0
    requires_schema = ("kernel_events",)
    requires_observed = (Capability.KERNEL_LOG,)
    what = (
        "kernel_events (カーネルログから抽出した I/O エラー・FS エラー・ハングタスク・"
        "ハードウェアエラー・segfault・USB 切断) を種類別に集計する"
    )
    why = (
        "ディスク故障・ハードウェア異常・ドライバ不具合は、性能指標には現れず"
        "カーネルログにだけ記録されることが多い"
    )
    manual_commands = [
        "journalctl -k -b all -p warning --since '2 days ago'",
        "dmesg -T | grep -iE 'error|fail|blocked|segfault|disconnect'",
    ]

    max_samples: int = 3
    positive_tunables = ("max_samples",)

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run KERNEL-ERROR-01 against the observation window."""
        rows = store.rows(
            "kernel_events",
            since=window.start_ts,
            until=store.events_end(window.end_ts),
        )

        by_kind: dict[str, list] = {}
        for row in rows:
            if row["kind"] in KERNEL_SEVERITY:
                by_kind.setdefault(row["kind"], []).append(row)

        findings: list[Finding] = []
        for kind, events in by_kind.items():
            label = kernlog.LABELS.get(kind, kind)
            findings.append(
                Finding(
                    rule_id=self.rule_id,
                    severity=KERNEL_SEVERITY[kind],
                    subject=label,
                    summary=f"カーネルログに{label}を {len(events)} 件記録",
                    evidence={
                        "kind": kind,
                        "label": label,
                        "count": len(events),
                        "first_ts": events[0]["ts"],
                        "last_ts": events[-1]["ts"],
                        "samples": [e["message"] for e in events[: self.max_samples]],
                    },
                    detected_at=(events[0]["ts"], events[-1]["ts"]),
                    confidence=Confidence.HIGH,
                )
            )
        return findings
