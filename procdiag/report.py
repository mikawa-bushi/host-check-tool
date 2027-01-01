"""Render a Diagnosis for humans (terminal), machines (JSON), or archive (HTML+SVG).

Conclusion-first layout mirrors netdiag/report.py: the headline is the root
cause and the next step; full evidence and proposal detail follow for readers
who want it.  The HTML output is completely self-contained — inline CSS, server-
side SVG charts, no CDN references — so it works in fully offline/air-gapped
factory environments.

Public API (called by cli.py):
    render_terminal(diag, *, color=True, verbose=False) -> str
    render_json(diag) -> str
    render_html(diag, charts=None, *, hostname_label=None, meta_hostname=None) -> str
    build_charts(store, *, since=None) -> ChartData
    render_comparison_terminal(cmp, *, color=True, verbose=False) -> str
    render_comparison_json(cmp) -> str

ChartData is a dataclass whose fields hold (ts, value) series for the main
system metrics, plus a ``spikes`` list for the spike-event section in HTML.
"""

from __future__ import annotations

import html as _html_lib
import json
import logging
import secrets
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Callable, List, Optional, Sequence, Tuple

import procdiag
from procdiag.compare import (
    COMPARE_FORMAT,
    Clear,
    Comparison,
    ComparisonRow,
    Detected,
    Side,
    SideName,
    SideState,
    Unknown,
    Verdict,
    Why,
)
from procdiag.compare import exit_code as compare_exit_code
from procdiag.core import (
    Capability,
    Confidence,
    CoverageGap,
    Diagnosis,
    Finding,
    Headline,
    ObservationQuality,
    Severity,
    SkippedRule,
    UncoveredRule,
    Window,
    configure_rule,
)
from procdiag.core.result import CHOSEN_PERIOD, RAW_PERIOD
from procdiag.core.util import (
    dumps_json,
    humanize_bytes,
    neutralize,
    neutralized_lines,
)
from procdiag.diagnosis.cpu import CpuSaturationRule, CpuSinglecoreRule
from procdiag.diagnosis.engine import holes_note
from procdiag.diagnosis.io_disk import usable_bytes
from procdiag.snapshot import CRITICAL, INFO, OK, WARNING, SnapshotItem
from procdiag.spikes import culprits
from procdiag.storage import Storage

if TYPE_CHECKING:
    from procdiag.config import ProcdiagConfig

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# ANSI colour helpers — matches netdiag palette
# ---------------------------------------------------------------------------

_ANSI: dict[Severity, str] = {
    Severity.CRITICAL: "\033[31m",
    Severity.WARNING: "\033[33m",
    Severity.INFO: "\033[36m",
}
_RESET = "\033[0m"
_BOLD = "\033[1m"
_GREEN = "\033[32m"


# Our colour codes travel through the lines as ``NUL <tag> <code> NUL`` and become
# the plain code in ``_finish``.  The tag is drawn once per process, so a colour
# code in host text (a process called "\x1b[32m") is not mistaken for ours.
_TAG = secrets.token_hex(8)
_OWN_SGR = (*_ANSI.values(), _RESET, _BOLD, _GREEN)


def _mark(code: str) -> str:
    return f"\x00{_TAG}{code}\x00"


def _c(code: str, color: bool) -> str:
    """Return the ANSI code (marked as ours) only when colour output is requested."""
    return _mark(code) if color and code else ""


def _finish(lines: List[str], color: bool) -> str:
    """Join *lines* into the terminal text: the one place host text is neutralised.

    Every item is one line.  Control characters and newlines inside it (a
    process name, a mount point, a kernel line) are shown as escapes, so they
    cannot clear the screen, hide the verdict or forge a line.  Only our own
    colour codes pass through, and only when colour was asked for.
    """
    text = neutralized_lines(
        lines, allow=tuple(_mark(code) for code in _OWN_SGR) if color else ()
    )
    for code in _OWN_SGR if color else ():
        text = text.replace(_mark(code), code)
    return text


def _related(f: Finding) -> List[str]:
    """The findings folded into *f*, each with its summary (only IDs if unknown)."""
    return [f"{c.rule_id} {c.summary}" for c in f.folded] or f.related


def _confidence_ja(conf: "Confidence | str") -> str:
    """Japanese label (高/中/低) for a Confidence enum or its string value."""
    value = getattr(conf, "value", conf)
    return {"high": "高", "medium": "中", "low": "低"}.get(value, value)


# ---------------------------------------------------------------------------
# ChartData — carries pre-built series for render_html / build_charts
# ---------------------------------------------------------------------------


@dataclass
class ChartData:
    """Holds time-series data for the HTML chart section.

    Each series is a list of ``(ts_epoch_float, value_float)`` pairs sorted
    by timestamp.  Missing data is represented by the series simply being
    empty — callers render a 'データなし' placeholder instead.

    ``psi`` holds three sub-series (cpu_some10, mem_some10, io_some10) in a
    single sequence of ``(ts, cpu, mem, io)`` tuples so the chart can draw
    them in one SVG element with shared x-axis.

    ``mounts`` is a dict mapping mountpoint -> series so each partition gets
    its own chart row.

    ``spikes`` is a list of plain dicts (ts, trigger_type, psi_snapshot,
    top_processes) used for the spike-event table in the HTML output, at most
    ``_SPIKE_TABLE_MAX`` of the newest; ``spike_total`` is how many existed.
    """

    cpu: List[Tuple[float, float]] = field(default_factory=list)
    cpu_max_core: List[Tuple[float, float]] = field(default_factory=list)
    mem_used: List[Tuple[float, float]] = field(default_factory=list)
    # PSI: list of (ts, cpu_some10, mem_some10, io_some10)
    psi: List[Tuple[float, float, float, float]] = field(default_factory=list)
    mounts: dict[str, List[Tuple[float, float]]] = field(default_factory=dict)
    spikes: List[dict] = field(default_factory=list)
    # How many spikes the period held; ``spikes`` keeps only the newest ones.
    spike_total: int = 0
    # Decision boundaries drawn as guide lines (the rules' effective values).
    core_pct_threshold: float = CpuSinglecoreRule.core_pct_threshold
    psi_cpu_threshold: float = CpuSaturationRule.psi_threshold


# ---------------------------------------------------------------------------
# spike-event formatting helpers
# ---------------------------------------------------------------------------


def _format_psi_snapshot(raw: object) -> str:
    """Turn a stored PSI-snapshot JSON into a compact human string.

    ``{"cpu_some10": 23.4, "mem_some10": 1.0, "io_some10": 9.2}`` ->
    ``"CPU 23% / MEM 1% / IO 9%"``.  Falls back to the raw text on any parse
    error so information is never silently lost.
    """
    if not raw:
        return ""
    try:
        d = json.loads(raw)
    except (ValueError, TypeError):
        return str(raw)
    if not isinstance(d, dict):
        return str(raw)

    def g(key: str) -> str:
        return _fmt_pct(d.get(key))

    return f"CPU {g('cpu_some10')} / MEM {g('mem_some10')} / IO {g('io_some10')}"


def _fmt_pct(v: object) -> str:
    """Format a numeric percentage, or '—' for missing/non-numeric values."""
    return f"{v:.0f}%" if isinstance(v, (int, float)) else "—"


# ---------------------------------------------------------------------------
# build_charts — read Storage and produce ChartData
# ---------------------------------------------------------------------------

# Column names per source table: (ts, cpu, max-core, mem, (psi cpu, mem, io)).
_SYS_CHART_COLUMNS = {
    "sys_rollup_1m": (
        "ts_min",
        "cpu_avg",
        "cpu_max_core_max",
        "mem_used_avg",
        ("psi_cpu_max", "psi_mem_max", "psi_io_max"),
    ),
    "sys_samples": (
        "ts",
        "cpu_total",
        "cpu_max_core",
        "mem_used",
        ("psi_cpu_some10", "psi_mem_some10", "psi_io_some10"),
    ),
}


# The spike table lists this many of the newest spikes of the period.
_SPIKE_TABLE_MAX = 100
# The 1-minute rollup is preferred (already aggregated) once it holds this many
# points; a shorter period is drawn from whichever table has more points.
_ROLLUP_MIN_POINTS = 60


def build_charts(
    store: Storage,
    *,
    since: float | None = None,
    until: float | None = None,
    config: "ProcdiagConfig | None" = None,
) -> ChartData:
    """Build a ChartData from a Storage instance.

    Reads sys_rollup_1m first (preferred because it is already aggregated);
    a period too short for a useful rollup line (a recording of a minute or
    two) is drawn from sys_samples instead.  Reads disk_samples for per-mount
    series.  Reads spike_events for the spikes list.  *since* / *until* are the
    diagnosed period (``Diagnosis.window``); without them the whole DB is read.

    Returns an empty ChartData (no exception) when the DB contains no data.
    With *config*, the threshold guide lines follow ``rules.overrides``.
    """
    charts = ChartData()
    if config is not None:
        core_rule, _ = configure_rule(CpuSinglecoreRule, config)
        psi_rule, _ = configure_rule(CpuSaturationRule, config)
        charts.core_pct_threshold = core_rule.core_pct_threshold
        charts.psi_cpu_threshold = psi_rule.psi_threshold

    try:
        _fill_system_series(charts, store, since, until)
        charts.mounts = _mount_series(
            store.rows("disk_samples", since=since, until=until)
        )
        spike_rows = store.rows("spike_events", since=since, until=until)
        charts.spike_total = len(spike_rows)
        charts.spikes = [
            {
                "ts": row["ts"],
                "trigger_type": row["trigger_type"],
                "psi_snapshot": row["psi_snapshot"],
                "top_processes": culprits(row["top_processes"], store),
            }
            for row in spike_rows[-_SPIKE_TABLE_MAX:]
        ]
    except (sqlite3.Error, OSError) as exc:
        # Expected DB/IO read error — return whatever was collected so far
        # rather than aborting the report, but log it so the gap is visible.
        # Any other (unexpected) exception propagates so bugs are not hidden.
        logger.warning("build_charts: チャート構築を中断しました: %s", exc)

    return charts


def _fill_system_series(
    charts: ChartData, store: Storage, since: float | None, until: float | None
) -> None:
    """Fill the cpu / max-core / mem / PSI series in a single pass.

    Reads one sys table instead of issuing one query per series (rollup
    preferred, raw samples when the period is too short for the rollup to draw
    a line); the column names differ between the two, so they are looked up for
    the table actually read.
    """
    table = "sys_rollup_1m"
    sys_rows = store.rows(table, since=since, until=until)
    if len(sys_rows) < _ROLLUP_MIN_POINTS:
        raw_rows = store.rows("sys_samples", since=since, until=until)
        if len(raw_rows) > len(sys_rows):
            table, sys_rows = "sys_samples", raw_rows
    ts_key, cpu_key, core_key, mem_key, psi_keys = _SYS_CHART_COLUMNS[table]

    for row in sys_rows:
        ts = row[ts_key]
        if ts is None:
            continue
        tsf = float(ts)
        for series, key in (
            (charts.cpu, cpu_key),
            (charts.cpu_max_core, core_key),
            (charts.mem_used, mem_key),
        ):
            v = row[key]
            if v is not None:
                series.append((tsf, float(v)))
        psi = [row[k] for k in psi_keys]
        if any(v is not None for v in psi):
            c_val, m_val, i_val = (float(v) if v is not None else 0.0 for v in psi)
            charts.psi.append((tsf, c_val, m_val, i_val))


def _mount_series(disk_rows: List[sqlite3.Row]) -> dict[str, List[Tuple[float, float]]]:
    """Per-mountpoint used% series from ``disk_samples``, as DISK-FULL-01 counts it."""
    mounts: dict[str, List[Tuple[float, float]]] = {}
    for row in disk_rows:
        mp, total, used = row["mountpoint"], row["total"], row["used"]
        if mp is None or total is None or used is None:
            continue
        capacity = usable_bytes(row)
        if capacity <= 0:
            continue
        mounts.setdefault(mp, []).append((float(row["ts"]), used / capacity * 100.0))
    return mounts


# ---------------------------------------------------------------------------
# rule-coverage helpers (shared by terminal / HTML)
# ---------------------------------------------------------------------------


def _coverage_summary(diag: Diagnosis) -> str | None:
    """One-line rule coverage, or None when nothing ran / no data at all.

    A healthy verdict only speaks for the rules that actually ran, so the
    report always says how many did — a short recording must not read as
    "all clear" (most regression rules need 6–24 h of data).
    """
    pending = [r for r in diag.skipped_rules if r.part is not None]
    n_eval = len(diag.evaluated_rules)
    n_skip = len(diag.skipped_rules) - len(pending)
    n_err = len(diag.errored_rules)
    n_unc = len(diag.uncovered_rules)
    total = n_eval + n_skip + n_err + n_unc
    if total == 0 or diag.no_data:
        return None
    if diag.fully_evaluated:
        return f"評価範囲: {total} ルールすべてを評価"
    if n_skip + n_err + n_unc:
        parts = [f"評価範囲: {total} ルール中 {n_eval} 件のみ評価"]
    else:
        parts = [f"評価範囲: {total} ルールを評価"]
    if n_skip:
        waits = [
            r.remaining_hours
            for r in diag.skipped_rules
            if r.part is None and r.within is None
        ]
        parts.append(
            f"観測時間不足で未評価 {n_skip} 件"
            + (
                f" (全ルールを評価するには、あと少なくとも {max(waits):.1f} 時間の"
                "記録が必要です)"
                if len(waits) == n_skip
                else ""
            )
        )
    blind = _uncovered(diag, blind=True)
    if n_unc - len(blind):
        parts.append(f"記録データが無く未評価 {n_unc - len(blind)} 件")
    if blind:
        lacked = "、".join(
            dict.fromkeys(Capability(n).label for r in blind for n in r.missing)
        )
        parts.append(f"記録時に {lacked} を観測できず未評価 {len(blind)} 件")
    if pending:
        waits = [r.remaining_hours for r in pending if r.within is None]
        parts.append(
            f"一部が未判定 {len({r.rule_id for r in pending})} 件"
            + (
                f" (あと最長 {max(waits):.1f} 時間の記録で判定できます)"
                if len(waits) == len(pending)
                else ""
            )
        )
    if diag.unjudged_parts:
        parts.append(
            f"一部を判定できていない {len(diag.unjudged_parts)} 件: "
            f"{', '.join(diag.unjudged_parts)} (詳細は備考)"
        )
    if n_err:
        parts.append(f"実行エラー {n_err} 件: {', '.join(diag.errored_rules)}")
    return " / ".join(parts) + _short_period_advice(diag)


def _short_period_advice(diag: Diagnosis) -> str:
    """What to do about the rules that recording on may never let judge."""
    periods = {r.within for r in diag.skipped_rules if r.within is not None}
    if not periods:
        return ""
    if CHOSEN_PERIOD in periods:
        return "。選んだ期間が短いため、--since / --until を広げるか外してください"
    ways = []
    if periods - {RAW_PERIOD}:
        ways.append("--since でもっと前からの期間を選ぶ")
    if RAW_PERIOD in periods:
        ways.append("config の retention.raw を延ばして記録する")
    return (
        "。1 日に短い時間しか記録しないなどで必要な時間に届かないときは、"
        + "か、".join(ways)
        + "と判定できます"
    )


def _uncovered(diag: Diagnosis, *, blind: bool) -> List[UncoveredRule]:
    """Uncovered rules the recording could not observe for (*blind*) or not."""
    return [
        r
        for r in diag.uncovered_rules
        if (r.reason is CoverageGap.NOT_OBSERVED) is blind
    ]


def _uncovered_list(rules: List[UncoveredRule]) -> str:
    return ", ".join(f"{r.rule_id} ({r.detail})" for r in rules)


def _skipped_by_wait(diag: Diagnosis) -> List[SkippedRule]:
    """Unevaluated rules, the one needing the longest further recording first."""
    return sorted(diag.skipped_rules, key=lambda r: -r.remaining_hours)


def _skipped_items(rules: List[SkippedRule]) -> List[Tuple[float, str, str]]:
    """``(hours to wait, rule ID, what is unevaluated)`` in the order met.

    A rule that did not run says how long to record.  A part of a rule that
    ran names what it left unjudged with each mount's wait, the mounts of one
    rule's part making one item.
    """
    groups: dict[Tuple[str, Optional[str]], List[SkippedRule]] = {}
    for r in rules:
        groups.setdefault((r.rule_id, r.part), []).append(r)
    items: List[Tuple[float, str, str]] = []
    for (rule_id, part), group in groups.items():
        wait = max(r.remaining_hours for r in group)
        if part is None:
            detail = group[0].wait
        else:
            where = "、".join(f"{r.subject} {r.wait}" for r in group)
            detail = f"{part}: {where}"
        items.append((wait, rule_id, detail))
    return items


def _skipped_what(r: SkippedRule) -> str:
    """The rule's title, with the part and mount it left unjudged if only a part."""
    return r.title if r.part is None else f"{r.title} ({r.part}: {r.subject})"


def _skipped_list(diag: Diagnosis) -> str:
    """``"MEM-PRESSURE-01 (あと 23.9h), DISK-FULL-01 (残り日数の予測: / あと 4.0h)"``."""
    items = sorted(_skipped_items(diag.skipped_rules), key=lambda i: -i[0])
    return ", ".join(f"{rule_id} ({detail})" for _, rule_id, detail in items)


# ---------------------------------------------------------------------------
# the verdict, said once for terminal and HTML
# ---------------------------------------------------------------------------


class Outcome(Enum):
    """What the report may say about the host, from the engine's own verdict."""

    PROBLEMS = "problems"  # a warning / critical finding
    INFO_ONLY = "info_only"  # findings, none of them warning / critical
    NO_DATA = "no_data"  # nothing was recorded
    NOT_EVALUATED = "not_evaluated"  # data, but no rule could judge it yet
    PARTIAL = "partial"  # no findings, some rules did not run
    CLEAR = "clear"  # no findings, every selected rule ran


def outcome_of(diag: Diagnosis) -> Outcome:
    if any(f.severity in (Severity.WARNING, Severity.CRITICAL) for f in diag.findings):
        return Outcome.PROBLEMS
    if diag.findings:
        return Outcome.INFO_ONLY
    if diag.no_data:
        return Outcome.NO_DATA
    if not diag.healthy:
        return Outcome.NOT_EVALUATED
    return Outcome.CLEAR if diag.fully_evaluated else Outcome.PARTIAL


def _self_load_text(q: ObservationQuality) -> str:
    if q.self_cpu_avg is None or q.self_cpu_max is None:
        return "未計測"
    return f"平均 {q.self_cpu_avg:.2f}%  最大 {q.self_cpu_max:.2f}%"


def _missing_io_text(q: ObservationQuality) -> str:
    return "未計測" if q.missing_io_pct is None else f"{q.missing_io_pct * 100:.1f}%"


def _throttle_text(q: ObservationQuality) -> str:
    """One slowdown is recorded once per step that widens the interval."""
    text = f"{q.throttle_events} 回"
    return f"{text} (間隔を広げた段の数)" if q.throttle_events else text


# ---------------------------------------------------------------------------
# render_terminal
# ---------------------------------------------------------------------------


def render_terminal(
    diag: Diagnosis, *, color: bool = True, verbose: bool = False
) -> str:
    """Render *diag* as a plain-text / ANSI terminal string.

    Layout mirrors netdiag render_terminal:
    1. Finding headline list (symbol + rule_id + subject + summary)
    2. '診断: 問題は見つかりませんでした。' only when the engine called the host
       healthy (info-only, nothing evaluated and no data each say so instead)
    3. '━━━ 診断 (Diagnosis) ━━━' separator followed by numbered proposals
    4. Observation-quality summary block
    5. (verbose) '推論過程:' section
    """
    lines: List[str] = []

    # --- Finding headline list ---
    for f in diag.findings:
        col = _c(_ANSI.get(f.severity, ""), color)
        sym = f.severity.symbol
        rule = f"[{f.rule_id}]".ljust(18)
        subj = f.subject.ljust(16)
        lines.append(f"{col}{sym}{_c(_RESET, color)} {rule} {subj} {f.summary}")

    lines.append("")

    outcome = outcome_of(diag)
    warn = _c(_ANSI.get(Severity.WARNING, ""), color)
    if outcome is Outcome.NO_DATA:
        lines.append(
            f"{_c(_BOLD, color)}{warn}"
            f"⚠ 観測データがありません。procdiag record でデータを記録してから "
            f"再度 check してください。{_c(_RESET, color)}"
        )
    elif outcome is Outcome.NOT_EVALUATED:
        lines.append(
            f"{_c(_BOLD, color)}{warn}"
            f"診断: 評価できたルールがありません。問題がないとはまだ言えません。"
            f"{_c(_RESET, color)}"
        )
    elif outcome in (Outcome.CLEAR, Outcome.PARTIAL):
        scope = "" if outcome is Outcome.CLEAR else "評価できた範囲では"
        lines.append(
            f"{_c(_BOLD, color)}{_c(_GREEN, color)}"
            f"診断: {scope}問題は見つかりませんでした。{_c(_RESET, color)}"
        )
    else:
        if outcome is Outcome.INFO_ONLY:
            info = _c(_ANSI[Severity.INFO], color)
            lines.append(
                f"{_c(_BOLD, color)}{info}"
                f"診断: critical / warning の問題はありません。"
                f"info の検出が {len(diag.findings)} 件あります。{_c(_RESET, color)}"
            )
        lines.append(f"{_c(_BOLD, color)}━━━ 診断 (Diagnosis) ━━━{_c(_RESET, color)}")
        for i, f in enumerate(diag.findings, 1):
            sev_col = _c(_ANSI.get(f.severity, ""), color)
            lines.append(
                f"{sev_col}{_c(_BOLD, color)}{i}. 推定原因: {f.rule_id} — {f.summary} "
                f"[確信度: {_confidence_ja(f.confidence)}]{_c(_RESET, color)}"
            )
            if f.proposal:
                for pline in f.proposal.splitlines():
                    lines.append(f"     {pline}")
            related = _related(f)
            if related:
                lines.append("     関連する検出 (同一原因とみられるもの):")
                lines += [f"       {item}" for item in related]

    # --- Rule coverage ---
    coverage = _coverage_summary(diag)
    if coverage is not None:
        if diag.fully_evaluated:
            lines.append(coverage)
        else:
            lines.append(f"{warn}⚠ {coverage}{_c(_RESET, color)}")
            if diag.skipped_rules:
                lines.append(f"  未評価: {_skipped_list(diag)}")
            for blind, label in (
                (False, "記録なしで未評価"),
                (True, "観測できず未評価"),
            ):
                rules = _uncovered(diag, blind=blind)
                if rules:
                    lines.append(f"  {label}: {_uncovered_list(rules)}")

    # --- Observation quality block ---
    q = diag.quality
    lines.append("")
    lines.append("--- 観測品質 ---")
    lines.append(
        f"  観測期間      : {q.span_hours:.1f} 時間{_window_text(diag.window)}"
    )
    lines.append(f"  欠測 gap 合計 : {q.gap_seconds:.0f} 秒")
    lines.append(f"  自己負荷      : {_self_load_text(q)}")
    lines.append(f"  I/O 欠損率    : {_missing_io_text(q)}")
    lines.append(f"  減速イベント  : {_throttle_text(q)}")
    for note in q.notes:
        lines.append(f"  備考: {note}")

    # --- Verbose reasoning ---
    if verbose and diag.reasoning:
        lines.append("")
        lines.append(f"{_c(_BOLD, color)}推論過程:{_c(_RESET, color)}")
        lines += [f"  {step}" for step in diag.reasoning]

    return _finish(lines, color)


# ---------------------------------------------------------------------------
# render_json
# ---------------------------------------------------------------------------


def render_json(diag: Diagnosis) -> str:
    """Render *diag* as a stable, machine-readable JSON string.

    Key names are fixed (never rename them) — external tools such as LLM
    pipelines and ticket systems depend on this shape.  ``healthy`` is true only
    when there is data, at least one rule ran and none found a warning or
    critical problem (info findings do not clear it); a quality value that was
    not measured is ``null``.
    """
    return dumps_json(
        {
            "healthy": diag.healthy,
            "no_data": diag.no_data,
            "findings": [f.to_dict() for f in diag.findings],
            "evaluated_rules": list(diag.evaluated_rules),
            "skipped_rules": [r.to_dict() for r in diag.skipped_rules],
            "errored_rules": list(diag.errored_rules),
            "uncovered_rules": [r.to_dict() for r in diag.uncovered_rules],
            "unjudged_rules": list(diag.unjudged_parts),
            "quality": diag.quality.to_dict(),
            "window": (
                {"start": _iso(diag.window.start_ts), "end": _iso(diag.window.end_ts)}
                if diag.window
                else None
            ),
            "reasoning": list(diag.reasoning),
            "generated_at": datetime.now(tz=timezone.utc).isoformat(),
            "procdiag_version": procdiag.__version__,
        }
    )


# ---------------------------------------------------------------------------
# SVG chart helpers
# ---------------------------------------------------------------------------

_SVG_PALETTE = ["#4a90d9", "#e06c2b", "#2ba56c"]
# Per-series dash patterns so PSI lines stay distinguishable without colour
# (red/green colour-blindness, monochrome print): CPU solid / MEM dashed /
# IO dotted.  Empty string = solid line.
_PSI_DASHES = ["", "6 3", "2 3"]

# Plot-area margins (px) leaving room for the axis and title labels.
_MARGIN_LEFT = 54  # the widest y-axis label: "1023.0GB"
_MARGIN_RIGHT = 8
_MARGIN_TOP = 16
_MARGIN_BOTTOM = 20
_PSI_LEGEND_H = 16


def _bucket_downsample(
    series: List[Tuple[float, float]], n_buckets: int
) -> List[Tuple[float, float]]:
    """Reduce *series* to at most *n_buckets* points using equal-width buckets.

    Each bucket keeps the average value (not just max) so the line stays
    smooth.  Empty buckets are omitted so the result may have fewer than
    *n_buckets* points.  LTTB is not required by the spec; equal-width buckets
    are sufficient and keep the implementation in stdlib-only territory.
    """
    if len(series) <= n_buckets:
        return series
    ts_start = series[0][0]
    ts_end = series[-1][0]
    span = ts_end - ts_start
    if span <= 0:
        return series[:n_buckets]
    bucket_width = span / n_buckets
    buckets: dict[int, List[float]] = {}
    ts_buckets: dict[int, List[float]] = {}
    for ts, val in series:
        idx = min(int((ts - ts_start) / bucket_width), n_buckets - 1)
        buckets.setdefault(idx, []).append(val)
        ts_buckets.setdefault(idx, []).append(ts)
    result: List[Tuple[float, float]] = []
    for idx in sorted(buckets):
        vals = buckets[idx]
        ts_vals = ts_buckets[idx]
        result.append((sum(ts_vals) / len(ts_vals), sum(vals) / len(vals)))
    return result


@dataclass
class _Plot:
    """Maps ``(ts, value)`` data onto the plot area of one SVG chart."""

    w: int
    chart_h: int
    ts_min: float
    ts_max: float
    y_range: float

    @property
    def chart_w(self) -> int:
        return self.w - _MARGIN_LEFT - _MARGIN_RIGHT

    def y(self, val: float) -> float:
        return round(
            _MARGIN_TOP + (1.0 - min(val, self.y_range) / self.y_range) * self.chart_h,
            1,
        )

    def xy(self, ts: float, val: float) -> Tuple[float, float]:
        span = max(self.ts_max - self.ts_min, 1)
        x = round(_MARGIN_LEFT + (ts - self.ts_min) / span * self.chart_w, 1)
        return x, self.y(val)

    def points(self, series: List[Tuple[float, float]]) -> str:
        """``x,y`` pairs for a ``<polyline points=…>`` attribute."""
        return " ".join("{},{}".format(*self.xy(ts, v)) for ts, v in series)

    def line(
        self, series: List[Tuple[float, float]], color: str, dash: str = ""
    ) -> str:
        """The series as a polyline, or one dot when it has a single point.

        A one-point polyline draws nothing, so a series with one point (a
        recording of a minute or two) would look like a missing chart.
        """
        if len(series) == 1:
            x, y = self.xy(*series[0])
            return f'<circle cx="{x}" cy="{y}" r="2.5" fill="{color}"/>'
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        return (
            f'<polyline points="{self.points(series)}" fill="none" stroke="{color}" '
            f'stroke-width="1.5" stroke-linejoin="round"{dash_attr}/>'
        )


def _empty_svg(w: int, h: int, label: str) -> str:
    """Placeholder chart shown when a series has no data."""
    return (
        _svg_open(w, h) + f'<text x="{w//2}" y="{h//2}" text-anchor="middle" '
        f'font-size="12" fill="#999">データなし: {_esc(label)}</text>'
        "</svg>"
    )


def _y_max_label_svg(text: str) -> str:
    """The y-axis maximum label in the top-left corner."""
    return (
        f'<text x="{_MARGIN_LEFT - 2}" y="{_MARGIN_TOP + 4}" '
        f'text-anchor="end" font-size="10" fill="#666">{_esc(text)}</text>'
    )


def _threshold_svg(plot: _Plot, threshold: float | None, label: str) -> str:
    """Dashed guide line marking a rule's decision boundary (empty if None)."""
    if threshold is None:
        return ""
    ty = plot.y(threshold)
    return (
        f'<line x1="{_MARGIN_LEFT}" y1="{ty}" x2="{plot.w - _MARGIN_RIGHT}" y2="{ty}" '
        f'stroke="#c0392b" stroke-width="1" stroke-dasharray="4 3" opacity="0.75"/>'
        f'<text x="{plot.w - _MARGIN_RIGHT}" y="{ty - 2}" text-anchor="end" '
        f'font-size="9" fill="#c0392b">{_esc(label)}</text>'
    )


def _time_axis_svg(plot: _Plot, y: int) -> str:
    """Start / end time labels along the x axis (host-local).

    HH:MM within one calendar day; with the date (MM/DD HH:MM) once the chart
    spans days, so a seven-day chart cannot be read as a single day.
    """
    start = datetime.fromtimestamp(plot.ts_min)
    end = datetime.fromtimestamp(plot.ts_max)
    fmt = "%H:%M" if start.date() == end.date() else "%m/%d %H:%M"
    return (
        f'<text x="{_MARGIN_LEFT}" y="{y}" font-size="10" fill="#666">'
        f"{_esc(start.strftime(fmt))}</text>"
        f'<text x="{plot.w - _MARGIN_RIGHT}" y="{y}" '
        f'text-anchor="end" font-size="10" fill="#666">'
        f"{_esc(end.strftime(fmt))}</text>"
    )


def _title_svg(plot: _Plot, label: str) -> str:
    """Bold chart title centred above the plot area."""
    return (
        f'<text x="{_MARGIN_LEFT + plot.chart_w // 2}" y="{_MARGIN_TOP - 2}" '
        f'text-anchor="middle" font-size="11" font-weight="bold" fill="#333">'
        f"{_esc(label)}</text>"
    )


def _svg_open(w: int, h: int) -> str:
    """Opening ``<svg>`` tag plus the chart background.

    With a viewBox the whole chart scales when the page is narrower than it.
    """
    return (
        f'<svg width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
        f'xmlns="http://www.w3.org/2000/svg">'
        f'<rect width="{w}" height="{h}" fill="#fafafa" rx="4"/>'
    )


def _polyline_svg(
    series: List[Tuple[float, float]],
    *,
    w: int = 720,
    h: int = 120,
    label: str = "",
    y_label: Callable[[float], str] = "{:.0f}%".format,
    y_max: float | None = None,
    color: str = "#4a90d9",
    threshold: float | None = None,
    threshold_label: str = "",
) -> str:
    """Generate a minimal SVG polyline for *series*.

    Downsamples to *w* points maximum so large series don't explode output
    size.  Draws start/end time labels and the y-axis maximum as *y_label* writes it.

    Returns a complete ``<svg>`` element string.
    """
    if not series:
        return _empty_svg(w, h, label)

    pts = _bucket_downsample(series, w)

    if y_max is None:
        v_max_data = max(v for _, v in pts)
        y_max = v_max_data if v_max_data > 0 else 1.0
    # Keep a threshold guide line on-scale when it sits above the data.
    if threshold is not None and threshold > y_max:
        y_max = threshold
    plot = _Plot(
        w=w,
        chart_h=h - _MARGIN_TOP - _MARGIN_BOTTOM,
        ts_min=pts[0][0],
        ts_max=pts[-1][0],
        y_range=y_max if y_max > 0 else 1.0,
    )

    return (
        _svg_open(w, h)
        + _y_max_label_svg(y_label(y_max))
        + _threshold_svg(plot, threshold, threshold_label)
        + plot.line(pts, color)
        + _time_axis_svg(plot, h - 4)
        + _title_svg(plot, label)
        + "</svg>"
    )


def _psi_svg(
    psi: List[Tuple[float, float, float, float]],
    *,
    w: int = 720,
    h: int = 120,
    threshold: float | None = None,
    threshold_label: str = "",
) -> str:
    """Generate a 3-series PSI SVG with a legend.

    *psi* is a list of (ts, cpu_some10, mem_some10, io_some10) tuples.
    """
    if not psi:
        return _empty_svg(w, h, "PSI")

    labels = ["CPU PSI", "MEM PSI", "IO PSI"]

    # Downsample each series independently
    # psi tuples are (ts, cpu, mem, io); after `t, *row` unpacking row=[cpu,mem,io]
    series_list = [
        _bucket_downsample([(t, row[idx]) for t, *row in psi], w) for idx in range(3)
    ]

    # y-max across all three series
    all_vals = [v for s in series_list for _, v in s]
    y_max_data = max(all_vals) if all_vals else 1.0
    # Expand the scale so a threshold guide above the data stays visible.
    if threshold is not None and threshold > y_max_data:
        y_max_data = threshold
    chart_h = h - _MARGIN_TOP - _MARGIN_BOTTOM - _PSI_LEGEND_H
    plot = _Plot(
        w=w,
        chart_h=chart_h,
        ts_min=psi[0][0],
        ts_max=psi[-1][0],
        y_range=y_max_data if y_max_data > 0 else 1.0,
    )

    lines_svg = "".join(
        plot.line(series, color, dash)
        for series, color, dash in zip(series_list, _SVG_PALETTE, _PSI_DASHES)
        if series
    )

    legend_y = h - _PSI_LEGEND_H + 2
    legend_svg = ""
    for idx, (lbl, col, dash) in enumerate(zip(labels, _SVG_PALETTE, _PSI_DASHES)):
        lx = _MARGIN_LEFT + idx * 100
        dash_attr = f' stroke-dasharray="{dash}"' if dash else ""
        legend_svg += (
            f'<line x1="{lx}" y1="{legend_y + 5}" x2="{lx + 14}" y2="{legend_y + 5}" '
            f'stroke="{col}" stroke-width="2"{dash_attr}/>'
            f'<text x="{lx + 18}" y="{legend_y + 8}" font-size="10" fill="#333">'
            f"{_esc(lbl)}</text>"
        )

    return (
        _svg_open(w, h)
        + _y_max_label_svg(f"{y_max_data:.0f}%")
        + _threshold_svg(plot, threshold, threshold_label)
        + lines_svg
        + _time_axis_svg(plot, _MARGIN_TOP + chart_h + _MARGIN_BOTTOM - 4)
        + _title_svg(plot, "PSI")
        + legend_svg
        + "</svg>"
    )


# ---------------------------------------------------------------------------
# render_html
# ---------------------------------------------------------------------------

_CSS = """
body { font-family: system-ui, sans-serif; margin: 2rem; color: #1a1a1a; }
h1 { font-size: 1.4rem; margin-bottom: .25rem; }
h2 { font-size: 1.1rem; margin-top: 2rem; border-bottom: 2px solid #ddd; padding-bottom: .25rem; }
h3 { font-size: 1rem; margin: 1rem 0 .25rem 0; }
table { border-collapse: collapse; width: 100%; margin: .75rem 0; }
td, th { padding: .35rem .6rem; border-bottom: 1px solid #ddd; font-size: .88rem; }
th { background: #f0f0f0; text-align: left; }
.badge-ok   { background: #d4edda; color: #155724; padding: .2rem .5rem; border-radius: 4px; font-weight: bold; }
.badge-warn { background: #fff3cd; color: #856404; padding: .2rem .5rem; border-radius: 4px; font-weight: bold; }
.badge-crit { background: #f8d7da; color: #721c24; padding: .2rem .5rem; border-radius: 4px; font-weight: bold; }
.badge-info { background: #d1ecf1; color: #0c5460; padding: .2rem .5rem; border-radius: 4px; font-weight: bold; }
.finding { border-left: 4px solid #c33; padding: .5rem 1rem; margin: 1rem 0; background: #fafafa; }
.finding.warning { border-color: #d90; }
.finding.info    { border-color: #17a2b8; }
.proposal p { margin: .3rem 0 .3rem 1rem; font-size: .9rem; }
.quality-block { background: #f8f9fa; padding: 1rem; border-radius: 4px; font-size: .9rem; }
.quality-block dt { font-weight: bold; float: left; width: 12em; }
.quality-block dd { margin-left: 13em; }
.chart-row { margin: .75rem 0; }
.chart-row svg { max-width: 100%; height: auto; }
.chart-label { font-size: .85rem; color: #555; margin-bottom: .1rem; }
.spike-table td { font-size: .82rem; }
@media print {
  /* Colour-independent fallback so a monochrome printout still distinguishes
     severities (badges become bordered, finding rules thicken their border). */
  .badge-ok, .badge-warn, .badge-info, .badge-crit {
    background: #fff !important; color: #000 !important; border: 1.5px solid #000;
  }
  .finding { border-left-width: 6px; }
}
"""


def _esc(s: object) -> str:
    """HTML-escape *s*, with control characters shown as escapes (so the file
    is as safe to ``cat`` as the terminal report)."""
    return _html_lib.escape(neutralize(str(s)))


def render_html(
    diag: Diagnosis,
    charts: "ChartData | None" = None,
    *,
    hostname_label: str | None = None,
    meta_hostname: str | None = None,
    snapshot: Sequence[SnapshotItem] | None = None,
) -> str:
    """Render a self-contained HTML report.

    Five sections:
    1. サマリ — health badge + finding count + finding list table
    2. 提案詳細 — per-finding 5-part proposal
    3. 時系列チャート — inline SVG charts from ChartData
    4. スパイクイベント一覧 — from ChartData.spikes
    5. 観測品質 — ObservationQuality details

    With *snapshot* (``quick``, which checks the host first) an いまの状態
    section with those items follows the summary.

    No external resources are referenced (no <script src>, no <link href>,
    no http:// / https:// URLs) — requirement from design doc §1.2.
    """
    # Determine title: explicit label > recorded meta hostname > default.
    title = hostname_label or meta_hostname or "procdiag レポート"

    # Times shown in the HTML (chart axes, spike table) come from
    # datetime.fromtimestamp() and are therefore in the host's *local* zone.
    # Keep the footer consistent (local + %Z) instead of mixing in UTC.
    generated_at = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")

    return f"""<!doctype html>
<html lang="ja"><head><meta charset="utf-8">
<title>{_esc(title)}</title>
<style>
{_CSS}
</style></head><body>
<h1>{_esc(title)}</h1>
<p style="color:#888;font-size:.85rem;">生成日時: {_esc(generated_at)} / procdiag {_esc(procdiag.__version__)} ／ 時刻はすべてホストのローカルタイム</p>
{_summary_section(diag)}
{_snapshot_section(snapshot)}
{_proposal_section(diag)}
{_charts_section(charts)}
{_spike_section(charts)}
{_quality_section(diag.quality, diag.window)}
</body></html>"""


def _summary_section(diag: Diagnosis) -> str:
    """① サマリ: health badge, verdict and the finding table."""
    outcome = outcome_of(diag)
    if outcome is Outcome.NO_DATA:
        badge = '<span class="badge-warn">観測データなし</span>'
        verdict = "観測データがありません。procdiag record でデータを記録してください"
    elif outcome is Outcome.NOT_EVALUATED:
        badge = '<span class="badge-warn">未評価</span>'
        verdict = "評価できたルールがありません。問題がないとはまだ言えません"
    elif outcome is Outcome.CLEAR:
        badge = '<span class="badge-ok">正常</span>'
        verdict = "問題は見つかりませんでした"
    elif outcome is Outcome.PARTIAL:
        badge = '<span class="badge-warn">問題なし (一部未評価)</span>'
        verdict = "評価できた範囲では問題は見つかりませんでした"
    elif outcome is Outcome.INFO_ONLY:
        n_info = len(diag.findings)
        badge = f'<span class="badge-info">参考 — info {n_info}件</span>'
        verdict = f"critical / warning の問題はありませんが、info の検出が {n_info} 件あります"
    else:
        n_crit = sum(1 for f in diag.findings if f.severity == Severity.CRITICAL)
        n_warn = sum(1 for f in diag.findings if f.severity == Severity.WARNING)
        if n_crit:
            badge = f'<span class="badge-crit">異常 — 重大 {n_crit}件</span>'
        else:
            badge = f'<span class="badge-warn">注意 — 警告 {n_warn}件</span>'
        verdict = f"{len(diag.findings)} 件の問題を検出"

    finding_rows = "".join(
        f"<tr>"
        f"<td>{_esc(f.severity.symbol)}</td>"
        f"<td>{_esc(f.rule_id)}</td>"
        f"<td>{_esc(f.subject)}</td>"
        f"<td>{_esc(f.summary)}</td>"
        f"<td>{_esc(_confidence_ja(f.confidence))}</td>"
        f"</tr>"
        for f in diag.findings
    )

    return f"""
<h2>① サマリ</h2>
<p>{badge} &nbsp; {_esc(verdict)}</p>
{_coverage_html(diag)}<table>
  <thead><tr><th></th><th>ルールID</th><th>対象</th><th>サマリ</th><th>確信度</th></tr></thead>
  <tbody>{finding_rows}</tbody>
</table>
"""


_SNAPSHOT_BADGE = {
    CRITICAL: ("badge-crit", "重大"),
    WARNING: ("badge-warn", "警告"),
    INFO: ("badge-info", "参考"),
    OK: ("badge-ok", "正常"),
}


def _snapshot_section(items: Sequence[SnapshotItem] | None) -> str:
    """いまの状態: the snapshot ``quick`` took before it recorded, one row per item."""
    if items is None:
        return ""
    rows = "".join(
        f'<tr><td><span class="{_SNAPSHOT_BADGE[i.status][0]}">'
        f"{_SNAPSHOT_BADGE[i.status][1]}</span></td>"
        f"<td>{_esc(i.category)}</td><td>{_esc(i.label)}</td>"
        f"<td>{_esc(i.detail)}</td><td>{_esc(i.hint)}</td></tr>"
        for i in items
    )
    count = {s: sum(1 for i in items if i.status == s) for s in (CRITICAL, WARNING)}
    return f"""
<h2>いまの状態 (snapshot)</h2>
<p>記録を始める前に確認した、いまのホストの状態です。重大 {count[CRITICAL]} 件 / 警告 {count[WARNING]} 件。</p>
<table>
  <thead><tr><th></th><th>分類</th><th>項目</th><th>状態</th><th>対処</th></tr></thead>
  <tbody>{rows}</tbody>
</table>
"""


def _coverage_html(diag: Diagnosis) -> str:
    """Coverage line plus, when incomplete, the table of unevaluated rules."""
    coverage = _coverage_summary(diag)
    if coverage is None:
        return ""
    html = f"<p>{_esc(coverage)}</p>\n"
    if diag.skipped_rules:
        rows = "".join(
            f"<tr><td>{_esc(r.rule_id)}</td><td>{_esc(_skipped_what(r))}</td>"
            f"<td>{r.required_hours:.1f} 時間</td><td>"
            + (r.wait if r.within else f"あと {r.remaining_hours:.1f} 時間")
            + "</td></tr>"
            for r in _skipped_by_wait(diag)
        )
        html += (
            "<table>\n  <thead><tr><th>未評価ルール</th><th>内容</th>"
            "<th>必要な観測時間</th><th>残り</th></tr></thead>\n"
            f"  <tbody>{rows}</tbody>\n</table>\n"
        )
    for blind, label in ((False, "記録なしで未評価"), (True, "観測できず未評価")):
        rules = _uncovered(diag, blind=blind)
        if not rules:
            continue
        rows = "".join(
            f"<tr><td>{_esc(r.rule_id)}</td><td>{_esc(r.title)}</td>"
            f"<td>{_esc(r.detail)}</td></tr>"
            for r in rules
        )
        html += (
            f"<table>\n  <thead><tr><th>{label}</th><th>内容</th>"
            "<th>理由</th></tr></thead>\n"
            f"  <tbody>{rows}</tbody>\n</table>\n"
        )
    return html


def _proposal_section(diag: Diagnosis) -> str:
    """② 提案詳細: one card per finding with its rendered proposal."""
    if not diag.findings:
        return "<h2>② 提案詳細</h2><p>検出された問題はありません。</p>"

    detail_html = ""
    for f in diag.findings:
        if f.proposal:
            proposal_html = "".join(
                f"<p>{_esc(line)}</p>" for line in f.proposal.splitlines()
            )
        else:
            proposal_html = "<p>（提案なし）</p>"

        related_html = ""
        related = _related(f)
        if related:
            items = "".join(f"<li>{_esc(item)}</li>" for item in related)
            related_html = f"<p><em>関連する検出 (同一原因とみられるもの):</em></p><ul>{items}</ul>"

        detail_html += f"""
<div class="finding {f.severity.value}">
  <h3>{_esc(f.severity.symbol)} {_esc(f.rule_id)} — {_esc(f.summary)} <small>[確信度: {_esc(_confidence_ja(f.confidence))}]</small></h3>
  <div class="proposal">{proposal_html}</div>
  {related_html}
</div>
"""
    return f"<h2>② 提案詳細</h2>\n{detail_html}"


def _charts_section(charts: "ChartData | None") -> str:
    """③ 時系列チャート: CPU, max core, memory, PSI and one chart per mount.

    The guide lines are the decision boundaries of the rules that read these
    series, taken from the rule classes so chart and rule cannot drift apart.
    """
    html = "<h2>③ 時系列チャート</h2>"
    if charts is None:
        return html + "<p>チャートデータなし。</p>"

    core_pct = charts.core_pct_threshold
    psi_pct = charts.psi_cpu_threshold
    mem_y_max = max(v for _, v in charts.mem_used) * 1.1 if charts.mem_used else None
    svgs = [
        _polyline_svg(charts.cpu, label="CPU使用率", y_max=100.0, color="#4a90d9"),
        _polyline_svg(
            charts.cpu_max_core,
            label="CPU最大コア",
            y_max=100.0,
            color="#e06c2b",
            threshold=core_pct,
            threshold_label=f"単一コア飽和 {core_pct:.0f}%",
        ),
        _polyline_svg(
            charts.mem_used,
            label="メモリ使用量",
            y_label=lambda used: humanize_bytes(int(used)),
            y_max=mem_y_max,
            color="#2ba56c",
        ),
        _psi_svg(
            charts.psi,
            threshold=psi_pct,
            threshold_label=f"CPU飽和 {psi_pct:.0f}%",
        ),
    ]
    for mp, series in sorted(charts.mounts.items()):
        svgs.append(
            _polyline_svg(
                series,
                label=f"ディスク {mp}",  # escaped once, by the SVG title helper
                y_max=100.0,
                color="#8e44ad",
            )
        )
    return html + "".join(f'<div class="chart-row">{svg}</div>' for svg in svgs)


def _spike_section(charts: "ChartData | None") -> str:
    """④ スパイクイベント一覧: time, trigger, PSI snapshot and culprits."""
    spikes = charts.spikes if charts else []
    total = max(charts.spike_total, len(spikes)) if charts else 0
    rows_html = ""
    for ev in spikes:
        ts_str = datetime.fromtimestamp(ev.get("ts", 0)).strftime("%Y-%m-%d %H:%M:%S")
        psi_str = _format_psi_snapshot(ev.get("psi_snapshot", ""))
        procs = ev.get("top_processes") or []
        if procs:
            procs_str = " / ".join(
                f"{_esc(p.get('name', '?'))}(pid {_esc(p.get('pid', '?'))}) "
                f"CPU {_fmt_pct(p.get('cpu_pct'))}"
                for p in procs
            )
        else:
            procs_str = "—"
        rows_html += (
            f"<tr class='spike-table'>"
            f"<td>{_esc(ts_str)}</td>"
            f"<td>{_esc(ev.get('trigger_type', ''))}</td>"
            f"<td><small>{_esc(psi_str)}</small></td>"
            f"<td><small>{procs_str}</small></td>"
            f"</tr>"
        )

    note = (
        f"<p>この期間のスパイクは全 {total} 件です。新しい {len(spikes)} 件を表示しています。</p>"
        if total > len(spikes)
        else ""
    )
    return f"""
<h2>④ スパイクイベント一覧</h2>
{note}<table>
  <thead><tr><th>時刻</th><th>種別</th><th>PSI (CPU/MEM/IO)</th><th>上位プロセス (CPU順)</th></tr></thead>
  <tbody>{rows_html if rows_html else '<tr><td colspan="4">イベントなし</td></tr>'}</tbody>
</table>
"""


def _pct2(value: float | None) -> str:
    return "未計測" if value is None else f"{value:.2f}%"


def _quality_section(q: ObservationQuality, window: Window | None) -> str:
    """⑤ 観測品質: how much the findings above can be trusted."""
    return f"""
<h2>⑤ 観測品質</h2>
<div class="quality-block">
  <dl>
    <dt>観測期間</dt><dd>{q.span_hours:.1f} 時間{_window_text(window)}</dd>
    <dt>欠測 gap 合計</dt><dd>{q.gap_seconds:.0f} 秒</dd>
    <dt>自己負荷 (平均)</dt><dd>{_pct2(q.self_cpu_avg)}</dd>
    <dt>自己負荷 (最大)</dt><dd>{_pct2(q.self_cpu_max)}</dd>
    <dt>I/O 欠損率</dt><dd>{_missing_io_text(q)}</dd>
    <dt>減速イベント</dt><dd>{_throttle_text(q)}</dd>
  </dl>
  {"".join(f"<p>備考: {_esc(n)}</p>" for n in q.notes)}
</div>
"""


def _local(ts: float) -> datetime:
    return datetime.fromtimestamp(ts).astimezone()


def _iso(ts: float | None) -> str | None:
    return None if ts is None else _local(ts).isoformat(timespec="seconds")


def _window_text(window: Window | None) -> str:
    if window is None:
        return ""
    start = _local(window.start_ts).strftime("%Y-%m-%d %H:%M")
    end = _local(window.end_ts).strftime("%Y-%m-%d %H:%M")
    return f" ({start} 〜 {end})"


def _value_text(state: SideState, headline: Headline) -> str:
    if isinstance(state, Unknown) or state.value is None:
        return "?"
    return f"{state.value:.{headline.digits}f}"


def _state_text(state: SideState) -> str:
    if isinstance(state, Detected):
        count = f", {state.count}件" if state.count > 1 else ""
        return f"検出 ({state.severity.value}{count})"
    if isinstance(state, Clear):
        return "検出なし"
    return "判定不能"


def _row_change(row: ComparisonRow) -> str:
    if row.headline is None:
        return f"{_state_text(row.before)} → {_state_text(row.after)}"
    h = row.headline
    text = (
        f"{h.label} {_value_text(row.before, h)} → {_value_text(row.after, h)} {h.unit}"
    )
    if isinstance(row.after, Detected):
        text += f"  (修正後も {row.after.severity.value})"
    elif (
        isinstance(row.after, Clear)
        and row.verdict is not Verdict.RESOLVED
        and "r2" in row.after.evidence
    ):
        text += f"  (修正後 R²={row.after.evidence['r2']:.2f})"
    return text


def _period_lines(side: Side, *, show_db: bool) -> List[str]:
    db = f"  [{side.db}]" if show_db else ""
    res = side.result
    if res is None:
        return [f"{side.name.label}: 期間内に記録がありません{db}"]
    start = _local(res.window.start_ts).strftime("%Y-%m-%d %H:%M")
    end = _local(res.window.end_ts).strftime("%Y-%m-%d %H:%M")
    period = (
        f"{side.name.label}: {start} 〜 {end}  {res.window.observed_hours:.1f} 時間"
        f" (うち生データ {res.raw_hours:.1f} 時間){db}"
    )
    if not res.window.holes:
        return [period]
    return [period, f"  {holes_note(res.window.holes)}"]


def _unevaluated_items(side: Side) -> List[Tuple[str, str]]:
    if side.result is None:
        return []
    diag = side.result.diagnosis
    return (
        [(rule_id, detail) for _, rule_id, detail in _skipped_items(diag.skipped_rules)]
        + [(r.rule_id, r.detail) for r in diag.uncovered_rules]
        + [(rid, "実行エラー") for rid in diag.errored_rules]
        + [
            (rid, note.removeprefix(f"{rid}: "))
            for rid, notes in diag.unjudged_parts.items()
            for note in notes
        ]
    )


_BLOCKED_ADVICE = {
    Why.TOO_SHORT: "記録時間が足りないものは、{longer}比べ直してください。",
    Why.PAIRED_BY_NAME: (
        "名前だけで突き合わせたものは、記録を続けても判定できません。"
        "行に示した両方の値から判断してください。"
    ),
}
_ROW_REASONS = "理由を行ごとに示しています。"


def _blocked_conclusion(cmp: Comparison) -> str:
    """Why exit code 3, and for each reason whether recording longer helps."""
    blocked = cmp.blocked_rows
    longer = "修正後の期間を長くして" if cmp.after_is_over else "記録を続けてから"
    if not blocked:
        hours = cmp.hours_to_judge
        wait = f"あと少なくとも {hours:.1f} 時間、" if hours is not None else ""
        return f"判定できません。{wait}{longer}比べ直してください。"
    reasons = dict.fromkeys(r.why for r in blocked)
    advice = [
        _BLOCKED_ADVICE[w].format(longer=longer)
        for w in reasons
        if w in _BLOCKED_ADVICE
    ]
    if any(w not in _BLOCKED_ADVICE for w in reasons):
        advice.append(f"それ以外は、{_ROW_REASONS}" if advice else _ROW_REASONS)
    return "判定できない検出があります。" + "".join(advice)


def _compare_conclusion(cmp: Comparison) -> str:
    code = compare_exit_code(cmp)
    if code == 1:
        return "修正後もまだ問題があります。"
    if cmp.before.result is None or cmp.after.result is None:
        return "片方の期間に記録がないため比較できません。"
    if code == 3:
        return _blocked_conclusion(cmp)
    if not cmp.rows:
        scope = (
            ""
            if cmp.before.result.diagnosis.fully_evaluated
            and cmp.after.result.diagnosis.fully_evaluated
            else "評価できた範囲では、"
        )
        return f"{scope}どちらの期間にも問題は検出されませんでした。"
    if all(r.verdict is Verdict.RESOLVED for r in cmp.rows):
        return "修正前に検出された問題はすべて解消しました。"
    if code == 2:
        return "修正後は info の検出のみです。"
    return "修正後に warning / critical の検出はありません。"


def _cols(text: str) -> int:
    return sum(2 if unicodedata.east_asian_width(ch) in "WF" else 1 for ch in text)


_VERDICT_ANSI = {
    Verdict.WORSE: _ANSI[Severity.CRITICAL],
    Verdict.NEW: _ANSI[Severity.CRITICAL],
    Verdict.UNCHANGED: _ANSI[Severity.WARNING],
    Verdict.NOT_EVALUABLE: _ANSI[Severity.WARNING],
    Verdict.IMPROVED: _GREEN,
    Verdict.RESOLVED: _GREEN,
}


def render_comparison_terminal(
    cmp: Comparison, *, color: bool = True, verbose: bool = False
) -> str:
    show_db = cmp.before.db != cmp.after.db
    zone = datetime.now().astimezone().strftime("%Z %z")
    reset = _c(_RESET, color)
    warn = _c(_ANSI[Severity.WARNING], color)
    lines = [
        *_period_lines(cmp.before, show_db=show_db),
        *_period_lines(cmp.after, show_db=show_db),
        f"時刻はこのホストのローカルタイム ({zone})",
    ]
    lines += [f"{warn}注意: {n.message}{reset}" for n in cmp.notes]
    lines.append("")

    width = max((_cols(r.label) for r in cmp.rows), default=0)
    for row in cmp.rows:
        col = _c(_VERDICT_ANSI[row.verdict], color)
        label = row.label + " " * (width - _cols(row.label))
        rule = f"[{row.rule_id}]".ljust(18)
        lines.append(
            f"{col}{row.verdict.symbol} {label}{reset}"
            f"  {rule} {row.subject.ljust(16)} {_row_change(row)}"
        )
        for name, state in ((SideName.BEFORE, row.before), (SideName.AFTER, row.after)):
            if isinstance(state, Unknown):
                lines.append(f"      {name.label}: {state.detail}")
        if row.paired_by_name:
            lines.append(
                f"      修正後: 修正前と同じコマンドラインの {row.subject} がありません。"
                f"値は名前だけで突き合わせた、コマンドラインの違う {row.subject} のものです"
            )
        if verbose and isinstance(row.after, Detected) and row.after.finding.proposal:
            lines += [f"      {p}" for p in row.after.finding.proposal.splitlines()]
    if cmp.rows:
        lines.append("")

    for side in (cmp.before, cmp.after):
        by_reason: dict[str, list[str]] = {}
        for rid, why in _unevaluated_items(side):
            by_reason.setdefault(why, []).append(rid)
        if by_reason:
            lines.append(f"{side.name.label}の未評価:")
            lines += [f"  {', '.join(r)}: {why}" for why, r in by_reason.items()]

    counts = [f"{v.label} {n} 件" for v, n in cmp.verdict_counts().items() if n]
    summary = " / ".join(counts) + "。" if counts else ""
    lines.append(f"{_c(_BOLD, color)}結果: {summary}{_compare_conclusion(cmp)}{reset}")

    if verbose:
        for side in (cmp.before, cmp.after):
            if side.result and side.result.diagnosis.reasoning:
                lines.append("")
                lines.append(f"{_c(_BOLD, color)}推論過程 ({side.name.label}):{reset}")
                lines += [f"  {step}" for step in side.result.diagnosis.reasoning]
    return _finish(lines, color)


def _state_dict(state: SideState) -> dict:
    if isinstance(state, Detected):
        return {
            "state": "detected",
            "severity": state.severity.value,
            "count": state.count,
            "value": state.value,
            "confidence": state.finding.confidence.value,
            "summary": state.finding.summary,
        }
    if isinstance(state, Clear):
        return {"state": "clear", "value": state.value, "evidence": state.evidence}
    return {"state": "unknown", "why": state.why.value, "detail": state.detail}


def _side_dict(side: Side) -> dict:
    res = side.result
    diag = res.diagnosis if res else Diagnosis(findings=[], healthy=True)
    return {
        "db": str(side.db),
        "hostname": side.hostname,
        "schema_version": side.schema_version,
        "requested": {
            "since": _iso(side.requested.since),
            "until": _iso(side.requested.until),
        },
        "window": (
            {"start": _iso(res.window.start_ts), "end": _iso(res.window.end_ts)}
            if res
            else None
        ),
        "span_hours": res.window.observed_hours if res else 0.0,
        "raw_hours": res.raw_hours if res else 0.0,
        "no_data": res is None,
        "evaluated_rules": list(diag.evaluated_rules),
        "skipped_rules": [r.to_dict() for r in diag.skipped_rules],
        "uncovered_rules": [r.to_dict() for r in diag.uncovered_rules],
        "unjudged_rules": list(diag.unjudged_parts),
        "errored_rules": list(diag.errored_rules),
        "quality": diag.quality.to_dict() if res else None,
    }


def _row_dict(row: ComparisonRow) -> dict:
    headline = None
    if row.headline is not None:
        headline = {
            "label": row.headline.label,
            "unit": row.headline.unit,
            "threshold": row.threshold,
        }
    return {
        "rule_id": row.rule_id,
        "title": row.title,
        "subject": row.subject,
        "identity": row.identity,
        "after_identity": row.after_identity,
        "verdict": row.verdict.value,
        "why": row.why.value,
        "label": row.label,
        "headline": headline,
        "before": _state_dict(row.before),
        "after": _state_dict(row.after),
    }


def render_comparison_json(cmp: Comparison) -> str:
    """Stable JSON (``"format": "procdiag-compare/1"``); key names are frozen."""
    notes = [
        {
            "kind": n.kind.value,
            "side": n.side.value if n.side else None,
            "detail": dict(n.detail),
            "message": n.message,
        }
        for n in cmp.notes
    ]
    return dumps_json(
        {
            "format": COMPARE_FORMAT,
            "verdict_counts": {v.value: n for v, n in cmp.verdict_counts().items()},
            "rows": [_row_dict(r) for r in cmp.rows],
            "before": _side_dict(cmp.before),
            "after": _side_dict(cmp.after),
            "notes": notes,
            "generated_at": datetime.now(tz=timezone.utc).isoformat(),
            "procdiag_version": procdiag.__version__,
        }
    )
