"""Crash diagnostic rules.

- **OOM-KILL-01**: Detect OOM-killed processes from the kernel's OOM lines
  recorded in ``kernel_events``, or by correlating process disappearance with
  memory crisis indicators in ``sys_samples``.  The rule operates entirely on
  the recorded DB so it works offline without any privilege escalation.  An
  optional ``journalctl`` probe can elevate confidence to HIGH when an
  OOM-kill log line matching the process name or PID is found.
- **UNCLEAN-SHUTDOWN-01**: Recording sessions that ended without a clean stop
  and were followed by a new boot (power loss, panic, hard reset).
- **SERVICE-RESTART-01**: systemd services in a crash/restart loop or failed.
- **KERNEL-ERROR-01**: Disk / filesystem / hardware errors from the kernel log.

OOM-KILL-01 design:

1. Identify processes whose last sample is significantly before the window
   end (> ``gap_threshold_s`` seconds) — the process disappeared while
   recording continued, distinguishing it from machine-wide stops.  A recorded
   kernel OOM line naming the PID (``kernel_events``) makes it a finding with
   HIGH confidence, also for a victim that its supervisor started again (same
   program, new PID); steps 2-4 apply only without one.  Without that line a
   program is judged as a whole, by its last process: a program that still
   runs, or whose process was replaced by another, has not lost a process to
   the OOM killer for all the samples can tell (a pool recycling its workers,
   a service restarted on purpose).
2. Exclude short-lived processes, which are expected to exit.  A recorded
   kernel line needs no lifetime.  Without one the *program* must have been
   recorded for at least ``min_lifetime_s`` seconds, from its first process to
   the end of its last: a service restarted by hand whose new process dies
   after 3 minutes, or a crash loop whose last process dies, is not a
   short-lived helper.  The finding shows the last process's own lifetime and,
   when only the program's passed, the program's.
3. Correlate with a memory-crisis window: if ``sys_samples`` in
   ``[last_ts - 180s, last_ts + 60s]`` contains any row where
   ``psi_mem_full10 >= 1.0`` OR ``swap_out > 0`` OR
   ``mem_available < 5% of mem_total``, the process is flagged.
4. Exclude trivial consumers: the RSS of the last sample must be >= 1% of
   estimated total memory (``mem_used + mem_available`` from the nearest
   sys_sample).  This estimation is documented as approximate in the method
   body.
5. All four conditions met → Finding(WARNING, MEDIUM, subject=process name).
6. Each kernel-confirmed kill is a finding of its own; a program is at most
   one more.  Cap at 5: kernel-confirmed first, then by last RSS descending.
7. Optional journal probe: calls ``_read_oom_journal`` (monkeypatchable),
   searches for process name / PID in OOM-kill log lines, elevates
   confidence to HIGH.

Design doc reference: procdiag_extension_proposal.md EXT-01 / OOM-KILL-01.
"""

from __future__ import annotations

import bisect
import itertools
import re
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


# The victim's PID in a kernel OOM line: "Killed process 1234 (name)" or, from
# Linux 4.19, "oom-kill:...,task=name,pid=1234,...".
_OOM_LINE_PID = re.compile(r"Killed process (\d+)|\bpid=(\d+)")


def _oom_line_pid(line: str) -> Optional[int]:
    m = _OOM_LINE_PID.search(line)
    return int(m.group(1) or m.group(2)) if m else None


# ---------------------------------------------------------------------------
# OOM-KILL-01 Rule
# ---------------------------------------------------------------------------


class _ProcessSpan(NamedTuple):
    """The first and last sample of one process in the window."""

    proc_id: int
    pid: int
    first_ts: float
    last_ts: float


class _Candidate(NamedTuple):
    """A process that disappeared as one killed for memory would.

    ``program_lifetime`` runs from the first sample of its program.  Without a
    ``kernel_line`` it always has a ``mem_total`` and a ``crisis``.
    """

    span: _ProcessSpan
    program_lifetime: float
    kernel_line: Optional[str]
    mem_total: Optional[int]
    crisis: Optional[dict]


def _process_spans(store: "Storage", window: Window) -> list[_ProcessSpan]:
    """Every process sampled in *window*, ordered by ``(proc_id, pid)``.

    ``GROUP BY proc_id, pid`` would sort every sample of the window.  Grouped
    by ``ts``, the order of the primary key, nothing is sorted.
    """
    spans: dict[str, list[float]] = {}  # "proc_id pid" -> [first ts, last ts]
    listed, running, seen_ts = None, set(), 0.0
    for ts, now_listed in store.conn.execute(
        "SELECT ts, group_concat(proc_id || ' ' || pid) FROM proc_samples "
        "WHERE ts >= ? AND ts <= ? GROUP BY ts ORDER BY ts",
        (window.start_ts, window.end_ts),
    ):
        if now_listed != listed:
            now_running = set(now_listed.split(","))
            for process in running - now_running:
                spans[process][1] = seen_ts
            for process in now_running - running:
                spans.setdefault(process, [ts, ts])
            listed, running = now_listed, now_running
        seen_ts = ts
    for process in running:
        spans[process][1] = seen_ts
    return sorted(
        _ProcessSpan(*map(int, process.split()), first_ts, last_ts)
        for process, (first_ts, last_ts) in spans.items()
    )


def _last_rss(
    store: "Storage", spans: list[_ProcessSpan]
) -> dict[tuple[int, int], int]:
    """RSS of each process's last sample that has one, by ``(proc_id, pid)``.

    A process that never had one (a kernel thread) is left out.
    """
    found: dict[tuple[int, int], int] = {}
    without: list[_ProcessSpan] = []
    for span in spans:
        row = store.conn.execute(
            "SELECT rss FROM proc_samples WHERE ts = ? AND proc_id = ? AND pid = ?",
            (span.last_ts, span.proc_id, span.pid),
        ).fetchone()
        if row["rss"] is not None and row["rss"] > 0:
            found[span.proc_id, span.pid] = int(row["rss"])
        else:
            without.append(span)
    if without:
        # One pass over the table for all of them.  A search back in time for
        # each would read it all again for every kernel thread.
        wanted = ", ".join(f"({span.proc_id}, {span.pid})" for span in without)
        for proc_id, pid, _ts, rss in store.conn.execute(
            # SQLite takes the bare rss from the row that has the MAX(ts).  The
            # index holds no rss, so going through it is slower than the table.
            "SELECT proc_id, pid, MAX(ts), rss FROM proc_samples NOT INDEXED "
            f"WHERE ts <= ? AND (proc_id, pid) IN (VALUES {wanted}) AND rss > 0 "
            "GROUP BY proc_id, pid",
            (max(span.last_ts for span in without),),
        ):
            found[proc_id, pid] = int(rss)
    return found


@register
class OomKillRule(Rule):
    """Detect OOM-killed processes from the kernel's line or a memory crisis.

    Queries ``proc_samples`` to find processes whose last recorded sample is
    significantly earlier than the window end (indicating the process exited
    while recording continued).  A recorded kernel OOM line naming the PID
    confirms the kill; without one, the program must have no process left,
    must have been recorded for ``min_lifetime_s`` and ``sys_samples`` must show
    memory-crisis indicators in a window around the disappearance of its last
    process.

    An optional ``journalctl`` probe (``_read_oom_journal``) can elevate
    confidence from MEDIUM to HIGH when a matching OOM-kill log line is found.
    The probe is silent when journalctl is unavailable.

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
        "消えたプロセスの PID を名指ししていれば、再起動されていても OOM kill とする。"
        "その行が無いときはプログラムごとに見て、プロセスが 1 つも残っておらず、"
        "プログラムが最初の記録から 10 分以上動いていれば (最後のプロセスが 10 分に"
        "満たなくても)、最後のプロセスの消滅タイミングと sys_samples のメモリ危機指標"
        "(psi_mem_full10 / swap_out / mem_available 急減)の相関で OOM kill を検出する"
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

    # Gap (seconds) between last proc_sample and window end that indicates the
    # process disappeared while recording continued (not a machine-wide stop).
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
    # mem_available fraction below which the system is considered in a
    # low-memory crisis.
    mem_avail_fraction: float = 0.05
    # Maximum number of findings to emit (sorted by last_rss descending).
    max_findings: int = 5
    positive_tunables = ("max_findings",)

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run OOM-KILL-01 against the observation window."""
        candidates = self._candidates(store, window)
        identities = store.proc_identities()
        last_rss_of = _last_rss(store, [c.span for c in candidates])
        findings: list[Finding] = []
        for candidate in candidates:
            span = candidate.span
            last_rss = last_rss_of.get((span.proc_id, span.pid), 0)
            # --- Condition 4: process was a significant memory consumer ---
            if (
                candidate.kernel_line is None
                and last_rss < candidate.mem_total * self.min_rss_fraction
            ):
                continue
            findings.append(
                self._finding(candidate, last_rss, identities.get(span.proc_id), window)
            )

        # --- The kernel's own kills first, cap at max_findings ---
        findings.sort(
            key=lambda f: ("kernel_line" in f.evidence, f.evidence["last_rss_bytes"]),
            reverse=True,
        )
        findings = findings[: self.max_findings]

        # --- Optional: journal probe to elevate confidence ---
        for finding in findings:
            if "kernel_line" not in finding.evidence:
                self._try_elevate_confidence(finding)

        return findings

    def _candidates(self, store: "Storage", window: Window) -> list[_Candidate]:
        """The processes that may have been killed, whatever their size."""
        sys_rows = store.rows(
            "sys_samples",
            since=window.start_ts,
            until=window.end_ts,
        )
        if not sys_rows:
            return []

        oom_lines = (
            store.rows(
                "kernel_events",
                since=window.start_ts - self.crisis_window_before_s,
                until=window.end_ts + self.crisis_window_after_s,
                where="kind = 'oom'",
            )
            if store.has_table("kernel_events")
            else []
        )
        # Reading every process sample is the expensive part, and only a crisis
        # or a kernel line can make one of them a finding.
        largest_total = max(self._estimate_mem_total(row) or 0 for row in sys_rows)
        if not oom_lines and not self._find_crisis_indicator(
            sys_rows, window.start_ts, window.end_ts, largest_total
        ):
            return []

        # The kernel's line names the process it killed, also one its supervisor
        # started again.  Without it, a program is judged by its last process:
        # one that was replaced by another of its program was not, for all we
        # know, killed.  The program's span from its first process, not that
        # process's own lifetime, tells a short-lived helper from a service.
        by_program: dict[int, list[_ProcessSpan]] = {}
        for span in _process_spans(store, window):
            by_program.setdefault(span.proc_id, []).append(span)
        candidates: list[_Candidate] = []
        for processes in by_program.values():
            last = max(processes, key=lambda span: span.last_ts)
            program_first_ts = min(span.first_ts for span in processes)
            for span in processes:
                kernel_line = self._kernel_line(oom_lines, span)
                if kernel_line is None and span is not last:
                    continue

                # --- Condition 1: recording continued after it disappeared ---
                if window.end_ts - span.last_ts <= self.gap_threshold_s:
                    continue

                # --- Condition 2: not a short-lived helper ---
                program_lifetime = span.last_ts - program_first_ts
                if kernel_line is None and program_lifetime < self.min_lifetime_s:
                    continue

                # --- Condition 3: memory crisis correlated with disappearance ---
                mem_total = self._estimate_mem_total(
                    self._nearest_sys_sample(span.last_ts, sys_rows)
                )
                crisis = (
                    self._find_crisis_indicator(
                        sys_rows,
                        span.last_ts - self.crisis_window_before_s,
                        span.last_ts + self.crisis_window_after_s,
                        mem_total,
                    )
                    if mem_total
                    else None
                )
                if kernel_line is None and crisis is None:
                    continue
                candidates.append(
                    _Candidate(span, program_lifetime, kernel_line, mem_total, crisis)
                )
        return candidates

    def _finding(
        self,
        candidate: _Candidate,
        last_rss: int,
        identity: Optional["ProcIdentity"],
        window: Window,
    ) -> Finding:
        proc_id, pid, first_ts, last_ts = candidate.span
        kernel_line = candidate.kernel_line
        mem_total = candidate.mem_total
        crisis = candidate.crisis
        lifetime = last_ts - first_ts
        process_name = identity.name if identity else f"proc_{proc_id}"

        lifetime_minutes = round(lifetime / 60.0, 1)
        evidence: dict = {
            "proc_id": proc_id,
            "process_name": process_name,
            "pid": pid,
            "script": script_label(identity.cmdline) if identity else None,
            "last_seen": last_ts,
            "last_rss_bytes": last_rss,
            "last_rss_mb": round(last_rss / MiB, 1),
            "mem_total_mb": round(mem_total / MiB, 1) if mem_total else None,
            "lifetime_minutes": lifetime_minutes,
            "min_lifetime_minutes": round(self.min_lifetime_s / 60.0, 1),
            "gap_to_window_end_s": round(window.end_ts - last_ts, 1),
            "crisis_indicator": crisis["type"] if crisis else None,
            "crisis_value": crisis["value"] if crisis else None,
            "crisis_ts": crisis["ts"] if crisis else None,
        }
        label = proc_label(process_name, evidence["script"], pid)
        if kernel_line is not None:
            evidence["kernel_line"] = kernel_line
            summary = (
                f"OOM Kill: {label} がカーネルに強制終了されました"
                f" (最終 RSS {evidence['last_rss_mb']:.1f} MB,"
                f" 生存 {lifetime_minutes}分)"
            )
        else:
            program_span = ""
            if lifetime < self.min_lifetime_s:
                program_minutes = round(candidate.program_lifetime / 60.0, 1)
                evidence["program_lifetime_minutes"] = program_minutes
                program_span = (
                    f" 同じプログラムの最初のプロセスから {program_minutes}分,"
                )
            summary = (
                f"OOM Kill 疑い: {label} が消滅"
                f" (最終 RSS {evidence['last_rss_mb']:.1f} MB,"
                f" 生存 {lifetime_minutes}分,{program_span}"
                f" 危機指標: {evidence['crisis_indicator']}={evidence['crisis_value']})"
            )

        return Finding(
            rule_id=self.rule_id,
            severity=Severity.WARNING,
            subject=process_name,
            summary=summary,
            evidence=evidence,
            detected_at=(first_ts, last_ts),
            confidence=Confidence.MEDIUM if kernel_line is None else Confidence.HIGH,
        )

    def _kernel_line(self, oom_lines: list, span: _ProcessSpan) -> Optional[str]:
        """The recorded kernel OOM line naming the process's PID around its end."""
        last_ts = span.last_ts
        return next(
            (
                row["message"]
                for row in oom_lines
                if last_ts - self.crisis_window_before_s
                <= row["ts"]
                <= last_ts + self.crisis_window_after_s
                and _oom_line_pid(row["message"]) == span.pid
            ),
            None,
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
        2. swap_out > 0
        3. mem_available < 5% of mem_total
        """
        threshold_5pct = mem_total * self.mem_avail_fraction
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
            swap_out = row["swap_out"]
            if swap_out is not None and swap_out > 0:
                return {"type": "swap_out", "value": int(swap_out), "ts": ts}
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
        searches for the process name or last-seen PID in OOM-kill log lines.
        Silently leaves confidence at MEDIUM on any failure, including if
        the caller-supplied function raises an exception (the defence-in-depth
        guard here mirrors the engine's per-rule try/except).
        """
        last_ts = finding.evidence.get("last_seen", 0.0)
        process_name = finding.evidence.get("process_name", "")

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

        # Check if any line references this process name.
        for line in journal_lines:
            if process_name and process_name.lower() in line.lower():
                finding.confidence = Confidence.HIGH
                finding.evidence["journal_line"] = line
                return

        # If we got OOM lines but none matched the process name,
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
            if not window.start_ts <= nxt["started_ts"] <= window.end_ts:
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
        )

        by_unit: dict[str, list] = {}
        for row in rows:
            by_unit.setdefault(row["unit"], []).append(row)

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
