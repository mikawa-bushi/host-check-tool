"""Diagnosis engine: run all registered rules against a Storage instance.

Maps ``netdiag/diagnosis/engine.py`` to the procdiag domain.  The key
differences from the netdiag engine:

- Rules are **independent** — no topological sort is needed.  Each rule
  queries the DB directly; there are no upstream dependencies.
- The window is determined from the DB's own data (``sys_samples`` min/max
  timestamps, falling back to rollup tables if raw samples were pruned).  A
  rule that reads only tables kept longer than the raw samples is judged on a
  longer one when that window is too short for it (``Engine._widened``).
- A per-rule minimum observation guard skips rules whose required window is
  longer than the recorded data (with a reasoning note); instantaneous rules
  (``min_observation_hours = 0.0``) still run on short recordings.
- Findings are **folded**: DISK-GROWTH-01 findings that share a mount-point
  with a DISK-FULL-01 finding are moved to ``Finding.folded`` (their IDs to
  ``Finding.related``) and removed from the top-level list.
- Each rule's ``evaluate()`` is wrapped in try/except; a crashing rule is
  logged to ``reasoning`` but does not abort the diagnosis.
- Proposals come from the per-rule functions in ``proposals.py``.
"""

from __future__ import annotations

import json
import re
import time
import traceback
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Optional

from ..config import ProcdiagConfig
from ..core import (
    Confidence,
    CoverageGap,
    Diagnosis,
    Finding,
    MeasuredRule,
    Measurement,
    ObservationQuality,
    Rule,
    Severity,
    SkippedRule,
    UncoveredRule,
    Unobserved,
    Window,
    all_rules,
    configure_rule,
    covers,
    rule_id_problems,
)
from ..core.result import (
    CHOSEN_PERIOD,
    RAW_PERIOD,
    blind_throughout,
    unobserved_hours,
)
from ..core.util import local_minute, parse_duration
from ..plugins import load_extra_rules, plugin_failures
from ..storage import OPTIONAL_SAMPLER_TABLES, RAW_TABLES
from .proposals import PROPOSALS

if TYPE_CHECKING:
    from ..storage import Storage

# ---------------------------------------------------------------------------
# Folding map: rule_id that should be absorbed → parent rule_id
# ---------------------------------------------------------------------------

_FOLD_INTO: dict[str, str] = {
    "DISK-GROWTH-01": "DISK-FULL-01",
}

# ---------------------------------------------------------------------------
# Severity sort order (lower index = higher priority)
# ---------------------------------------------------------------------------

_SEVERITY_ORDER = {
    Severity.CRITICAL: 0,
    Severity.WARNING: 1,
    Severity.INFO: 2,
}
_CONFIDENCE_ORDER = {
    Confidence.HIGH: 0,
    Confidence.MEDIUM: 1,
    Confidence.LOW: 2,
}


def _traceback_lines(exc: BaseException) -> list[str]:
    """*exc* as reasoning steps, one per line of the stack.

    The message after the stack can carry host text, so it stays one step and
    its line breaks are shown as escapes when the report is rendered.
    """
    lines = [
        line
        for frame in traceback.format_tb(exc.__traceback__)
        for line in frame.rstrip("\n").split("\n")
    ]
    return [
        "Traceback (most recent call last):",
        *lines,
        *(m.rstrip("\n") for m in traceback.format_exception_only(exc)),
    ]


# A stretch without a system sample is a hole in the recording when it is
# longer than this, well above the step of the coarsest rows (1-minute
# rollups) and well below a stopped recorder or a powered-off night ...
_MIN_HOLE_SECONDS = 300.0
# ... or than this many sampling steps of a recording that samples more
# slowly (the recorder calls a job this many intervals late a gap).
_HOLE_STEPS = 3
_DAY_SECONDS = 86400.0
# Raw samples are deleted hourly, so the default period is up to this much off.
_WORTH_WIDENING_SECONDS = 3600.0
# Holes listed by name in the quality notes; the rest are only counted.
_HOLES_LISTED = 5

# Leading "<delay>s" token in a gap event's detail (see recorder._on_gap).
_GAP_DELAY_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?)s")


def _parse_gap_delay_seconds(detail: Optional[str]) -> float:
    """Extract the leading ``<delay>s`` seconds value from a gap event detail.

    ``recorder._on_gap`` formats the detail as ``"<delay>s ジョブ<name>"``.
    Returns ``0.0`` when *detail* is missing or does not start with that token,
    so an unparseable row contributes nothing to the gap total rather than
    raising.
    """
    if not detail:
        return 0.0
    m = _GAP_DELAY_RE.match(detail)
    return float(m.group(1)) if m else 0.0


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


@dataclass
class _RuleResults:
    """What the rules of one run found, and what kept others from running."""

    reasoning: list[str]
    findings: list[Finding] = field(default_factory=list)
    evaluated: list[str] = field(default_factory=list)
    skipped: list[SkippedRule] = field(default_factory=list)
    errored: list[str] = field(default_factory=list)
    uncovered: list[UncoveredRule] = field(default_factory=list)
    measurements: dict[str, list[Measurement]] = field(default_factory=dict)
    config_notes: list[str] = field(default_factory=list)
    unjudged_parts: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Rules judged on a longer period than the diagnosis, by that period.
    widened: dict[tuple[float, float], list[str]] = field(default_factory=dict)

    def not_recorded(self, gap: UncoveredRule) -> None:
        self.reasoning.append(
            f"{gap.rule_id}: 入力データが無いため未評価 ({', '.join(gap.missing)})"
        )
        self.uncovered.append(gap)

    def too_short(
        self,
        rule: Rule,
        why: str,
        *,
        required: float,
        remaining: float,
        within: Optional[str],
    ) -> None:
        skipped = SkippedRule(
            rule_id=rule.rule_id,
            title=rule.title,
            required_hours=required,
            remaining_hours=remaining,
            within=within,
        )
        self.reasoning.append(f"{rule.rule_id}: {why} ({skipped.wait})")
        self.skipped.append(skipped)


class Engine:
    """Run registered rules against a :class:`~procdiag.storage.Storage`
    instance and return a :class:`~procdiag.core.Diagnosis`.

    Usage::

        engine = Engine(config)
        with Storage(db_path, read_only=True) as store:
            diag = engine.run(store)
    """

    def __init__(
        self,
        config: ProcdiagConfig,
        *,
        verbose: bool = False,
    ) -> None:
        self.config = config
        self.verbose = verbose

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def select(
        self,
        only: Optional[list[str]] = None,
        skip: Optional[list[str]] = None,
    ) -> list[type[Rule]]:
        """Return the rule classes that will be run.

        Loads ``config.rules.extra_rules`` so their IDs are known, then
        applies ``config.rules.disabled``, then *only* / *skip*.
        Returns rule class objects (not instances) so the caller can inspect
        class attributes before deciding to instantiate them.

        Raises :class:`ValueError` (one problem per line) when a rule ID in
        ``rules.disabled`` / *only* / *skip* is not registered, when *only*
        names a disabled rule, or when no rule is left to run, so a mistake
        never quietly changes which rules a "no problem" verdict covers.
        """
        load_problems = self._load_extra_rules([])
        disabled = set(self.config.rules.disabled)
        registry = all_rules()  # {rule_id: RuleClass}
        problems = [
            *rule_id_problems("rules.disabled", self.config.rules.disabled),
            *rule_id_problems("--only", only or []),
            *rule_id_problems("--skip", skip or []),
            *(
                f"--only: {rule_id} は rules.disabled で無効にしているため実行できません"
                for rule_id in only or []
                if rule_id in disabled
            ),
        ]
        if problems:
            # An ID that no rule has may be one of the rules that did not load.
            raise ValueError("\n".join([*problems, *load_problems]))

        candidates: list[type[Rule]] = [
            cls for rule_id, cls in registry.items() if rule_id not in disabled
        ]
        if only:
            only_set = set(only)
            candidates = [c for c in candidates if c.rule_id in only_set]
        if skip:
            skip_set = set(skip)
            candidates = [c for c in candidates if c.rule_id not in skip_set]
        if not candidates:
            raise ValueError(
                "実行するルールがありません (rules.disabled と --only / --skip で"
                "すべて除外されています)"
            )
        return candidates

    def required_hours(
        self,
        only: Optional[list[str]] = None,
        skip: Optional[list[str]] = None,
    ) -> float:
        return max(
            (
                configure_rule(cls, self.config)[0].min_observation_hours
                for cls in self.select(only=only, skip=skip)
            ),
            default=0.0,
        )

    def run(
        self,
        store: "Storage",
        only: Optional[list[str]] = None,
        skip: Optional[list[str]] = None,
        *,
        window: Optional[Window] = None,
    ) -> Diagnosis:
        """Evaluate all selected rules and return a :class:`Diagnosis`.

        *window* defaults to the DB's own bounds (``check``), and a rule may
        then be judged on a longer one (see :meth:`_widened`); a given window
        is used verbatim and ``no_data`` then means no system sample inside it.
        Either way its holes (see :func:`_hole_seconds`) are read from the DB
        and are not observed time.

        Steps:

        0. Load ``config.rules.extra_rules`` modules so their ``@register``
           decorators fire before rule selection (load failures are recorded
           in ``reasoning`` and never abort the diagnosis).
        1. Determine the observation window from the DB.
        2. Run each rule (with try/except firewall). A rule is skipped while
           the window less its holes is shorter than its configured
           ``min_observation_hours``
           (``Rule.configure`` applies ``config.rules.min_observation_hours``,
           the one knob for the regression rules per design §6.3/§8).  A rule
           whose declared inputs (``requires_schema`` / ``requires_rows``,
           and ``Rule.missing_rows``) are missing for the window, or whose
           ``requires_observed`` no recording in the window could observe, is
           not run and is listed in ``uncovered_rules``.  A rule that ran but
           left a part of its verdict unjudged for lack of recording says so
           through ``Rule.pending_parts``, which join ``skipped_rules`` (the
           rule stays in ``evaluated_rules``); one that left a part unjudged
           for another reason says so through ``Rule.coverage_notes``, which
           become quality notes.
        3. Write the proposal text of each Finding.
        4. Fold DISK-GROWTH-01 into DISK-FULL-01 (and any future fold pairs).
        5. Sort by severity → confidence.
        6. Build ObservationQuality from DB statistics.
        """
        reasoning: list[str] = []

        # --- Step 0: load user-supplied extra rule modules ---
        # Their @register decorators must fire before select()/all_rules().
        load_problems = self._load_extra_rules(reasoning)

        # --- Step 1: determine window ---
        chosen = window is not None
        if window is None:
            window, has_data = self._determine_window(store, reasoning)
        else:
            has_data = store.system_bounds(window.start_ts, window.end_ts) is not None
        if has_data:
            window = _with_holes(store, window)
        observed_hours = window.observed_hours

        if not has_data:
            reasoning.append(
                "観測データがありません（DB にサンプルが1件もありません）。"
                "procdiag record でデータを記録してから再度実行してください。"
            )

        if self.verbose:
            reasoning.append(
                f"観測ウィンドウ: {window.span_hours:.1f}h "
                f"({window.start_ts:.0f} – {window.end_ts:.0f}), "
                f"うち記録 {observed_hours:.1f}h"
            )

        # --- Step 2: run rules (per-rule observation guard) ---
        rule_classes = self.select(only=only, skip=skip)
        blind_periods = store.unobserved_periods() if has_data else []
        unobserved = _cut_to(window, blind_periods)
        results = _RuleResults(reasoning)
        coverage_cache: dict[tuple[str, str, float], bool] = {}
        for rule_cls in rule_classes:
            self._run_rule(
                rule_cls,
                store,
                window,
                chosen or not has_data,
                coverage_cache,
                blind_periods,
                results,
            )

        # --- Step 3: render proposals ---
        for finding in results.findings:
            finding.proposal = self._render_proposal(finding, reasoning)

        # --- Step 4: fold ---
        findings = fold(results.findings)
        kept = {id(f) for f in findings}
        folded = [f for f in results.findings if id(f) not in kept]

        # --- Step 5: sort ---
        findings.sort(
            key=lambda f: (
                _SEVERITY_ORDER.get(f.severity, 99),
                _CONFIDENCE_ORDER.get(f.confidence, 99),
            )
        )

        # --- Step 6: build quality ---
        quality = self._build_quality(
            store,
            window,
            events_in_window=has_data,
            unobserved=unobserved,
            unjudged=[n for notes in results.unjudged_parts.values() for n in notes],
        )
        quality.notes[:0] = load_problems
        quality.notes.extend(results.config_notes)
        quality.notes.extend(
            f"{', '.join(rules)} は、生データの残る期間より前の記録も使い、"
            f"{local_minute(start)} 以降の {hours:.1f} 時間で判定しました"
            for (start, hours), rules in results.widened.items()
        )
        if has_data:
            quality.notes.extend(_adjusted_config_notes(store, window))

        # Healthy is a verdict, so it needs data and at least one rule that ran.
        healthy = (
            has_data
            and bool(results.evaluated)
            and not any(
                f.severity in (Severity.WARNING, Severity.CRITICAL) for f in findings
            )
        )

        return Diagnosis(
            findings=findings,
            healthy=healthy,
            reasoning=reasoning,
            quality=quality,
            no_data=not has_data,
            window=window if has_data else None,
            evaluated_rules=results.evaluated if has_data else [],
            skipped_rules=results.skipped,
            errored_rules=results.errored,
            uncovered_rules=results.uncovered,
            unjudged_parts=results.unjudged_parts,
            config_notes=results.config_notes,
            measurements=results.measurements,
            folded=folded,
            unobserved=unobserved,
        )

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _too_short(
        self,
        rule: Rule,
        store: "Storage",
        window: Window,
        coverage_cache: dict[tuple[str, str, float], bool],
        blind_periods: list[Unobserved],
    ) -> bool:
        """Whether a longer *window* may let *rule* judge more."""
        if not covers(window.observed_hours, rule.min_observation_hours):
            return True
        if self._coverage_gap(store, rule, window, coverage_cache, blind_periods):
            return False
        return rule.recording_shortfall_hours(store, window) > 0 or any(
            not covers(window.observed_hours, part.required_hours)
            for part in rule.pending_parts(store, window)
        )

    def _widened(
        self,
        rule: Rule,
        store: "Storage",
        window: Window,
        coverage_cache: dict[tuple[str, str, float], bool],
        blind_periods: list[Unobserved],
    ) -> Window:
        """The default *window*, longer where *rule* needs it and may have it.

        The default period is what the raw samples cover.  They go after
        ``retention.raw`` and sooner when the DB reaches its size limit, and on
        a PC that is off at night they hold a few hours.  A rule whose tables
        are kept for months is not bound to that.  One that needs hours of
        recording gets the two days it has under the default retention, and a
        rule that is still short goes back a day at a time, no further than it
        needs nor than ``_look_back_days``.
        """
        if not _outlives_raw(rule):
            return window
        for days in range(Rule._look_back_days, rule._look_back_days + 1):
            usual = days == Rule._look_back_days and rule.min_observation_hours > 0
            if not usual and not self._too_short(
                rule, store, window, coverage_cache, blind_periods
            ):
                break
            recorded = store.system_bounds(
                window.end_ts - days * _DAY_SECONDS, window.end_ts
            )
            if recorded and recorded[0] < window.start_ts - _WORTH_WIDENING_SECONDS:
                window = _with_holes(store, Window(recorded[0], window.end_ts))
        return window

    def _limited_to(
        self,
        rule: Rule,
        store: "Storage",
        window: Window,
        chosen: bool,
        required: float,
    ) -> Optional[str]:
        """The period that has to hold *required* hours, if it does not just grow.

        None when recording on gets *rule* there.  It does not for a period that
        was chosen and is over, nor is it certain to for one whose oldest hours
        drop out as new ones come in.
        """
        recorded = store.system_bounds()
        if recorded is None or covers(window.observed_hours, required):
            return None
        if chosen:
            over = recorded[1] > window.end_ts + _MIN_HOLE_SECONDS
            return CHOSEN_PERIOD if over else None
        retention = self.config.retention
        if _outlives_raw(rule):
            days = rule._look_back_days
            kept = min(days * 24, parse_duration(retention.rollup) / 3600.0)
            period = f"直近 {days:g} 日"
        else:
            kept = parse_duration(retention.raw) / 3600.0
            period = RAW_PERIOD
        drops_out = recorded[0] < window.start_ts - 60
        return period if drops_out or not covers(kept, required) else None

    def _run_rule(
        self,
        rule_cls: type[Rule],
        store: "Storage",
        window: Window,
        chosen: bool,
        coverage_cache: dict[tuple[str, str, float], bool],
        blind_periods: list[Unobserved],
        results: _RuleResults,
    ) -> None:
        """Run one rule, or say why it cannot run, into *results*."""
        rule, config_error = configure_rule(rule_cls, self.config)
        eff_min = rule.min_observation_hours
        measured: Optional[list[Measurement]] = None
        try:
            diagnosed = window
            if not chosen:
                window = self._widened(
                    rule, store, window, coverage_cache, blind_periods
                )
            if not covers(window.observed_hours, eff_min):
                results.too_short(
                    rule,
                    "観測時間不足のためスキップ: "
                    f"{window.observed_hours:.1f}h < {eff_min:.1f}h",
                    required=eff_min,
                    remaining=max(eff_min - window.observed_hours, 0.1),
                    within=self._limited_to(rule, store, window, chosen, eff_min),
                )
                return
            gap = self._coverage_gap(store, rule, window, coverage_cache, blind_periods)
            if gap is not None:
                results.not_recorded(gap)
                return
            missing = rule.missing_rows(store, window)
            if missing:
                results.not_recorded(
                    UncoveredRule(
                        rule.rule_id,
                        rule.title,
                        CoverageGap.NOT_RECORDED,
                        missing,
                    )
                )
                return
            shortfall = rule.recording_shortfall_hours(store, window)
            if shortfall > 0:
                shortfall = max(shortfall, 0.1)
                required = window.observed_hours + shortfall
                results.too_short(
                    rule,
                    "判定に必要な観測が足りないためスキップ",
                    required=required,
                    remaining=shortfall,
                    # Hours recorded from now on count in full, so only a period
                    # that is over cannot get them.
                    within=(
                        self._limited_to(rule, store, window, chosen, required)
                        if chosen
                        else None
                    ),
                )
                return
            if isinstance(rule, MeasuredRule):
                measured = rule.assess(store, window)
                found = rule.report(measured)
            else:
                found = rule.evaluate(store, window)
            # tuple() here: what an extra rule returns wrong is that rule's error.
            notes = tuple(rule.coverage_notes(store, window))
            if notes:
                results.unjudged_parts[rule.rule_id] = notes
            pending = [
                replace(
                    p,
                    within=self._limited_to(
                        rule, store, window, chosen, p.required_hours
                    ),
                )
                for p in rule.pending_parts(store, window)
            ]
            if pending:
                waits = "、".join(f"{p.part} {p.subject} {p.wait}" for p in pending)
                results.reasoning.append(
                    f"{rule.rule_id}: 記録が足りず判定していない部分があります ({waits})"
                )
                results.skipped.extend(pending)
        except Exception as exc:
            msg = (
                f"ルール {rule.rule_id} で例外が発生しました: "
                f"{type(exc).__name__}: {exc}"
            )
            results.reasoning.append(msg)
            if self.verbose:
                results.reasoning.extend(_traceback_lines(exc))
            results.errored.append(rule.rule_id)
            return
        results.evaluated.append(rule.rule_id)
        if window is not diagnosed:
            judged_on = (window.start_ts, window.observed_hours)
            results.widened.setdefault(judged_on, []).append(rule.rule_id)
        if config_error is not None:
            # Said for a rule that ran: a skipped one was not read with the default.
            results.reasoning.append(
                f"{rule.rule_id}: 設定の適用に失敗 — 既定値で評価: {config_error}"
            )
            results.config_notes.append(config_error)
        if measured is not None:
            results.measurements[rule.rule_id] = measured

        if self.verbose:
            for f in found:
                results.reasoning.append(
                    f"{f.rule_id} [{f.severity.value}] {f.subject}: {f.summary}"
                )

        results.findings.extend(found)

    @staticmethod
    def _coverage_gap(
        store: "Storage",
        rule: Rule,
        window: Window,
        cache: dict[tuple[str, str, float], bool],
        blind_periods: list[Unobserved],
    ) -> Optional[UncoveredRule]:
        def exists(name: str) -> bool:
            key = ("schema", name, 0.0)
            if key not in cache:
                table, _, column = name.partition(".")
                cache[key] = (
                    store.has_column(table, column)
                    if column
                    else store.has_table(table)
                )
            return cache[key]

        def has_rows(name: str) -> bool:
            key = ("rows", name, window.start_ts)
            if key not in cache:
                table, _, column = name.partition(".")
                if column:
                    found = store.has_values(
                        table, column, window.start_ts, window.end_ts
                    )
                else:
                    found = (
                        store.time_bounds(table, window.start_ts, window.end_ts)
                        is not None
                    )
                cache[key] = found or (
                    table in OPTIONAL_SAMPLER_TABLES
                    and store.time_bounds(table) is None
                )
            return cache[key]

        needed = dict.fromkeys((*rule.requires_schema, *rule.requires_rows))
        missing = tuple(n for n in needed if not exists(n))
        if missing:
            return UncoveredRule(
                rule.rule_id, rule.title, CoverageGap.SCHEMA_MISSING, missing
            )
        blind = [
            p
            for p in _cut_to(window, blind_periods)
            if p.capability in rule.requires_observed
        ]
        if blind_throughout(blind, window):
            lacked = tuple(dict.fromkeys(p.capability.value for p in blind))
            return UncoveredRule(
                rule.rule_id, rule.title, CoverageGap.NOT_OBSERVED, lacked
            )
        tables = [n for n in rule.requires_rows if "." not in n]
        columns = [n for n in rule.requires_rows if "." in n]
        empty = tuple(t for t in tables if not has_rows(t)) or tuple(
            c for c in columns if not has_rows(c)
        )
        if empty:
            return UncoveredRule(
                rule.rule_id, rule.title, CoverageGap.NOT_RECORDED, empty
            )
        return None

    def _load_extra_rules(self, reasoning: list[str]) -> list[str]:
        """Import ``config.rules.extra_rules`` so their @register decorators fire.

        Load failures are recorded in *reasoning* (surfaced by ``--verbose`` and
        always present in the JSON report) and never abort the diagnosis.
        Returns one sentence for each module or installed plugin that did not
        load, for the quality notes: a rule that is not there is not evaluated,
        and a report that says nothing about it reads as "checked and fine".
        """
        problems = [
            f"プラグイン {name} を読み込めなかったため、そのルールは評価していません ({msg})"
            for name, msg in plugin_failures()
        ]
        for name, ok, msg in load_extra_rules(self.config.rules.extra_rules):
            if not ok:
                reasoning.append(f"追加ルール {name} の読み込みに失敗しました: {msg}")
                problems.append(
                    f"追加ルールのモジュール {name} を読み込めなかったため、"
                    f"そのルールは評価していません ({msg})"
                )
            elif self.verbose:
                reasoning.append(f"追加ルール {name} を読み込みました")
        return problems

    def _determine_window(
        self, store: "Storage", reasoning: list[str]
    ) -> tuple[Window, bool]:
        """Derive the observation window and whether the DB held any samples.

        Returns ``(window, has_data)``.  ``has_data`` is False only when neither
        ``sys_samples`` nor ``sys_rollup_1m`` contained a single row; in that
        case the window is a zero-span placeholder and the caller must treat
        the result as "no observation", **not** as "healthy" (otherwise an empty
        DB would render a green『問題なし』and exit 0 — a false negative).
        """
        bounds = store.window_bounds()
        if bounds is None:
            # No data at all — zero-span placeholder; signalled via has_data.
            now = time.time()
            return Window(start_ts=now, end_ts=now), False

        lo, hi, used_fallback = bounds
        if used_fallback:
            reasoning.append(
                "sys_samples が空のため sys_rollup_1m でウィンドウを決定しました"
            )
        return Window(start_ts=lo, end_ts=hi), True

    def _render_proposal(self, finding: Finding, reasoning: list[str]) -> str:
        """The proposal text for *finding*; empty for a rule that has none."""
        write = PROPOSALS.get(finding.rule_id)
        if write is None:
            return ""
        try:
            return write(finding.evidence).strip()
        except Exception as exc:
            reasoning.append(
                f"{finding.rule_id} の提案文の生成に失敗しました: "
                f"{type(exc).__name__}: {exc}"
            )
            return f"[提案文の生成に失敗: {exc}]"

    def _build_quality(
        self,
        store: "Storage",
        window: Window,
        *,
        events_in_window: bool,
        unobserved: list[Unobserved],
        unjudged: list[str],
    ) -> ObservationQuality:
        """Assemble ObservationQuality from DB statistics over *window*.

        *unjudged* are the ``Rule.coverage_notes`` of the rules that ran.
        """
        since, until = (
            (window.start_ts, window.end_ts) if events_in_window else (None, None)
        )
        logged_until = None if until is None else store.events_end(until)

        def events(kind: str, *, end: Optional[float] = until) -> list:
            return store.rows(
                "ops_events", since=since, until=end, where=f"kind = '{kind}'"
            )

        # Gap total: the holes, plus the delay seconds of each gap event
        # ("<delay>s ジョブ<name>") that is not one of them.  A job late after
        # a suspend reports the hole it ends, which is counted already; the
        # 1-minute rows end that hole up to a minute before the event.
        gap_seconds = sum(end - start for start, end in window.holes)
        for r in events("gap"):
            delay = _parse_gap_delay_seconds(r["detail"])
            if not any(
                start < r["ts"] and r["ts"] - delay < end for start, end in window.holes
            ):
                gap_seconds += delay

        # Self CPU from sys_samples — aggregated in SQL so a long recording is
        # not materialised into Python just to compute avg/max.
        self_cpu_avg, self_cpu_max = store.self_cpu_stats(
            window.start_ts, window.end_ts
        )

        throttle_events = len(events("throttle_down"))
        missing_io_pct = store.missing_io_ratio(window.start_ts, window.end_ts)

        notes: list[str] = list(unjudged)
        if missing_io_pct is not None and missing_io_pct > 0.1:
            notes.append(
                f"io_counters 欠損率 {missing_io_pct:.0%} — "
                "非 root 実行のため他ユーザープロセスの I/O が読めません"
            )
        notes.extend(r["detail"] for r in events("data_lost", end=logged_until))
        if window.holes:
            notes.append(holes_note(window.holes))
        future = store.future_bounds()
        if future is not None:
            notes.append(
                f"{local_minute(future[0])} 〜 {local_minute(future[1])} の時刻の"
                "記録は、いまより先の時刻のため診断に使っていません"
                " (記録中に時計が戻されたと考えられます)"
            )
        notes.extend(
            f"{local_minute(r['ts'])} に時計の巻き戻しを検出しました。"
            "それより前の記録の時刻は、実際より進んでいた可能性があります"
            for r in events("clock_skew")
        )
        notes.extend(_unobserved_notes(unobserved, window))
        if events_in_window:
            notes.extend(
                dict.fromkeys(
                    f"記録中に失敗した処理があります ({local_minute(ts)} 以降): {detail}"
                    for ts, _, session_end, detail in store.session_events(
                        "sampler_failed"
                    )
                    if ts <= logged_until and session_end > window.start_ts
                )
            )

        return ObservationQuality(
            span_hours=window.observed_hours,
            gap_seconds=gap_seconds,
            missing_io_pct=missing_io_pct,
            self_cpu_avg=self_cpu_avg,
            self_cpu_max=self_cpu_max,
            throttle_events=throttle_events,
            notes=notes,
        )


def _outlives_raw(rule: Rule) -> bool:
    """Whether every table *rule* needs rows of is kept longer than raw samples."""
    tables = {name.partition(".")[0] for name in rule.requires_rows}
    return bool(tables) and not tables & set(RAW_TABLES)


def _with_holes(store: "Storage", window: Window) -> Window:
    """*window* with the stretches in it that were not recorded."""
    holes = store.system_holes(
        window.start_ts, window.end_ts, longer_than=_hole_seconds(store)
    )
    return replace(window, holes=tuple(holes))


def _cut_to(window: Window, periods: list[Unobserved]) -> list[Unobserved]:
    return [p for u in periods if (p := u.within(window))]


def _hole_seconds(store: "Storage") -> float:
    """How long a stretch without a system sample must be to be a hole."""
    return max(_MIN_HOLE_SECONDS, late_seconds(store))


def late_seconds(store: "Storage") -> float:
    """How long after a system sample the next one is overdue.

    The sampling step is ``sampling.system_interval`` of the recording's
    config in ``meta``; a DB without it is taken to sample every second.
    """
    try:
        interval = float(
            json.loads(store.meta()["config"])["sampling"]["system_interval"]
        )
    except (KeyError, TypeError, ValueError):
        interval = 1.0
    return _HOLE_STEPS * interval


def _adjusted_config_notes(store: "Storage", window: Window) -> list[str]:
    """Where a recording in *window* ran with other settings than its config file's.

    A unit that restarts logs the same sentence in each session: one note,
    from the first session that did.
    """
    first: dict[str, float] = {}
    for ts, _, until, detail in store.session_events("config_adjusted"):
        if ts <= window.end_ts and until > window.start_ts:
            first.setdefault(detail, ts)
    return [
        f"記録の設定を調整して記録しました ({local_minute(ts)} 以降): {detail}"
        for detail, ts in first.items()
    ]


def _unobserved_notes(unobserved: list[Unobserved], window: Window) -> list[str]:
    """One note per reason the recording could not observe something."""
    by_reason: dict[str, list[Unobserved]] = {}
    for p in unobserved:
        by_reason.setdefault(p.reason, []).append(p)
    notes = []
    for reason, periods in by_reason.items():
        if blind_throughout(periods, window):
            notes.append(f"{reason} (診断した期間の全体)")
            continue
        start = min(p.start_ts for p in periods)
        end = max(p.end_ts for p in periods)
        hours = unobserved_hours(periods, window)
        notes.append(
            f"{reason} (診断した期間のうち {local_minute(start)} 〜"
            f" {local_minute(end)} の {hours:.1f} 時間)"
        )
    return notes


def holes_note(holes: tuple[tuple[float, float], ...]) -> str:
    """Say where the recording was interrupted, for a reader of a report."""
    total_hours = sum(end - start for start, end in holes) / 3600.0
    listed = [
        f"{local_minute(start)} 〜 {local_minute(end)}"
        f" ({(end - start) / 3600.0:.1f} 時間)"
        for start, end in holes[:_HOLES_LISTED]
    ]
    if len(holes) > _HOLES_LISTED:
        listed.append(f"ほか {len(holes) - _HOLES_LISTED} か所")
    return (
        f"記録が途切れていた {len(holes)} か所 (合計 {total_hours:.1f} 時間) は"
        "観測時間に数えず、増加の傾きもまたいで求めていません: " + "、".join(listed)
    )


# ---------------------------------------------------------------------------
# fold() — Finding consolidation
# ---------------------------------------------------------------------------


def fold(findings: list[Finding]) -> list[Finding]:
    """Absorb child findings into their parent Finding's ``related`` list.

    Currently: DISK-GROWTH-01 findings whose ``subject`` (mountpoint) matches
    a DISK-FULL-01 finding are removed from the top-level list, appended to
    the parent's ``folded`` and their ``rule_id`` to its ``related``.

    The fold table ``_FOLD_INTO`` is a plain dict and can be extended for
    future rule relationships without changing this function.
    """
    parents = {
        (f.rule_id, f.subject): f for f in findings if f.rule_id not in _FOLD_INTO
    }
    kept: list[Finding] = []
    for f in findings:
        parent_id = _FOLD_INTO.get(f.rule_id)
        parent = None if parent_id is None else parents.get((parent_id, f.subject))
        if parent is None:
            kept.append(f)
        else:
            parent.related.append(f.rule_id)
            parent.folded.append(f)
    return kept
