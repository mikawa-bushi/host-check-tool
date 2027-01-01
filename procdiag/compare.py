"""Compare a period before a fix with one after it."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterator, Mapping, Optional, Union

from .core import (
    Diagnosis,
    Finding,
    Headline,
    MeasuredRule,
    Measurement,
    Severity,
    SkippedRule,
    Window,
    configure_rule,
    get_rule,
)
from .core.result import CoverageGap, Unobserved, covers, unobserved_hours
from .core.util import local_minute
from .diagnosis import Engine
from .storage import RAW_TABLES, Storage, StorageVersionError

if TYPE_CHECKING:
    from .config import ProcdiagConfig

COMPARE_FORMAT = "procdiag-compare/1"
MATERIAL_CHANGE = 0.2
_MINUTE_IN_HOURS = 1 / 60
# The recorder deletes expired raw rows once an hour, so two recordings with one
# ``retention.raw`` keep raw hours that differ by up to that.
_RAW_PURGE_HOURS = 1.0

_SEVERITY_RANK = {Severity.INFO: 0, Severity.WARNING: 1, Severity.CRITICAL: 2}


class CompareError(ValueError):
    pass


@dataclass(frozen=True)
class Period:
    """A requested half-open period ``[since, until)``; None is an open end."""

    since: Optional[float]
    until: Optional[float]


@dataclass(frozen=True)
class SplitRequest:
    db: Path
    at: float


@dataclass(frozen=True)
class PeriodsRequest:
    before_db: Path
    after_db: Path
    before: Period
    after: Period


CompareRequest = Union[SplitRequest, PeriodsRequest]


def parse_instant(text: str) -> float:
    """Epoch seconds for an ISO 8601 time; no offset means this host's zone."""
    raw = text.strip()
    iso = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        return datetime.fromisoformat(iso).timestamp()
    except ValueError:
        raise CompareError(
            f"時刻の形式が不正です: '{text}' (例: 2026-10-28 09:00)"
        ) from None


def parse_period(text: str) -> Period:
    """``START..END`` (half-open); either end may be omitted."""
    if ".." not in text:
        message = f"期間は START..END の形で指定してください (片側は省略可): '{text}'"
        if text.endswith(".db") or os.path.isfile(text):
            message += (
                "。2 つの DB を比べるときは、オプションを付けずに並べます: "
                "procdiag compare 修正前.db 修正後.db"
            )
        raise CompareError(message)
    start, _, end = text.partition("..")
    period = Period(
        parse_instant(start) if start.strip() else None,
        parse_instant(end) if end.strip() else None,
    )
    if (
        period.since is not None
        and period.until is not None
        and period.since >= period.until
    ):
        raise CompareError(f"期間の開始が終了以降です: '{text}'")
    return period


def plan_request(
    *,
    dbs: tuple[str, ...],
    default_db: str,
    at: Optional[str],
    before: Optional[str],
    after: Optional[str],
) -> CompareRequest:
    if len(dbs) not in (0, 2):
        raise CompareError(
            "DB は 2 つ (修正前 修正後) 指定するか、省略して --db / 設定の DB を使ってください"
        )
    if dbs:
        if at is not None:
            raise CompareError(
                "--at は DB を 1 つだけ使うときの指定です"
                " (2 つの DB では --before / --after で期間を絞れます)"
            )
        whole = Period(None, None)
        return PeriodsRequest(
            Path(dbs[0]),
            Path(dbs[1]),
            parse_period(before) if before else whole,
            parse_period(after) if after else whole,
        )
    db = Path(default_db)
    if at is not None:
        if before or after:
            raise CompareError("--at と --before / --after は同時に指定できません")
        return SplitRequest(db, parse_instant(at))
    if not (before and after):
        raise CompareError(
            "1 つの DB では --at か、--before と --after の両方を指定してください"
        )
    return PeriodsRequest(db, db, parse_period(before), parse_period(after))


def check_order(before: Period, after: Period) -> None:
    end = before.until if before.until is not None else float("inf")
    start = after.since if after.since is not None else float("-inf")
    if end > start:
        raise CompareError(
            "修正前と修正後の期間が重なっています。"
            "1 つの DB では、修正前の期間は修正後の期間より前に終わる必要があります"
        )


class Why(str, Enum):
    """Machine-stable reason behind a verdict or an unknown side (JSON ``why``)."""

    FINDING_CLEARED = "finding_cleared"
    BELOW_THRESHOLD = "below_threshold"
    ABOVE_THRESHOLD = "above_threshold"
    SEVERITY_LOWER = "severity_lower"
    VALUE_BETTER = "value_better"
    WITHIN_TOLERANCE = "within_tolerance"
    NO_COMPARABLE_VALUE = "no_comparable_value"
    SEVERITY_HIGHER = "severity_higher"
    VALUE_WORSE = "value_worse"
    FINDING_APPEARED = "finding_appeared"
    NO_DATA = "no_data"
    TOO_SHORT = "too_short"
    NOT_RECORDED = "not_recorded"
    NOT_OBSERVED = "not_observed"
    SCHEMA_MISSING = "schema_missing"
    RULE_ERRORED = "rule_errored"
    SUBJECT_NOT_OBSERVED = "subject_not_observed"
    PAIRED_BY_NAME = "paired_by_name"

    @property
    def label(self) -> str:
        return _WHY_JA[self]


_WHY_JA = {
    Why.FINDING_CLEARED: "検出が消え、値もしきい値の半分以下",
    Why.BELOW_THRESHOLD: "しきい値未満",
    Why.ABOVE_THRESHOLD: "しきい値以上",
    Why.SEVERITY_LOWER: "重大度が下がった",
    Why.VALUE_BETTER: f"値が {MATERIAL_CHANGE:.0%} 以上改善",
    Why.WITHIN_TOLERANCE: f"値の変化が {MATERIAL_CHANGE:.0%} 未満",
    Why.NO_COMPARABLE_VALUE: "比べられる値がない",
    Why.SEVERITY_HIGHER: "重大度が上がった",
    Why.VALUE_WORSE: f"値が {MATERIAL_CHANGE:.0%} 以上悪化",
    Why.FINDING_APPEARED: "修正後に新たに検出",
    Why.NO_DATA: "期間内に記録がない",
    Why.TOO_SHORT: "記録時間が足りない",
    Why.NOT_RECORDED: "期間内に必要な記録がない",
    Why.NOT_OBSERVED: "記録時に観測できなかった",
    Why.SCHEMA_MISSING: "DB の版が古い",
    Why.RULE_ERRORED: "ルールの実行エラー",
    Why.SUBJECT_NOT_OBSERVED: "対象を測定できなかった",
    Why.PAIRED_BY_NAME: "名前だけで突き合わせた",
}


@dataclass(frozen=True)
class Detected:
    severity: Severity
    count: int
    value: Optional[float]
    finding: Finding


@dataclass(frozen=True)
class Clear:
    value: Optional[float]
    evidence: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Unknown:
    why: Why
    detail: str


SideState = Union[Detected, Clear, Unknown]


class Verdict(str, Enum):
    WORSE = "worse"
    NEW = "new"
    UNCHANGED = "unchanged"
    IMPROVED = "improved"
    NOT_EVALUABLE = "not_evaluable"
    RESOLVED = "resolved"

    @property
    def label(self) -> str:
        return _VERDICT_JA[self][0]

    @property
    def symbol(self) -> str:
        return _VERDICT_JA[self][1]


_VERDICT_JA = {
    Verdict.WORSE: ("悪化", "↗"),
    Verdict.NEW: ("新規", "＋"),
    Verdict.UNCHANGED: ("変化なし", "＝"),
    Verdict.IMPROVED: ("改善", "↘"),
    Verdict.NOT_EVALUABLE: ("判定不能", "？"),
    Verdict.RESOLVED: ("解消", "✔"),
}


def _material_change(before: float, after: float) -> Optional[Why]:
    rel = (after - before) / max(abs(before), 1e-9)
    if abs(rel) < MATERIAL_CHANGE:
        return None
    return Why.VALUE_BETTER if rel < 0 else Why.VALUE_WORSE


def classify(
    before: SideState, after: SideState, threshold: Optional[float]
) -> tuple[Verdict, Why]:
    if isinstance(after, Unknown):
        return Verdict.NOT_EVALUABLE, after.why
    if isinstance(before, Unknown):
        return Verdict.NOT_EVALUABLE, before.why
    if isinstance(before, Clear) and isinstance(after, Detected):
        return Verdict.NEW, Why.FINDING_APPEARED
    if isinstance(before, Detected) and isinstance(after, Clear):
        if after.value is None or threshold is None or after.value <= threshold / 2:
            return Verdict.RESOLVED, Why.FINDING_CLEARED
        change = (
            _material_change(before.value, after.value)
            if before.value is not None
            else None
        )
        if change is Why.VALUE_WORSE:
            return Verdict.WORSE, Why.VALUE_WORSE
        if change is None:
            return Verdict.UNCHANGED, Why.WITHIN_TOLERANCE
        if after.value < threshold:
            return Verdict.IMPROVED, Why.BELOW_THRESHOLD
        return Verdict.IMPROVED, Why.ABOVE_THRESHOLD
    if isinstance(before, Detected) and isinstance(after, Detected):
        rank = _SEVERITY_RANK[after.severity] - _SEVERITY_RANK[before.severity]
        if rank > 0:
            return Verdict.WORSE, Why.SEVERITY_HIGHER
        if rank < 0:
            return Verdict.IMPROVED, Why.SEVERITY_LOWER
        if before.value is None or after.value is None:
            return Verdict.UNCHANGED, Why.NO_COMPARABLE_VALUE
        change = _material_change(before.value, after.value)
        if change is Why.VALUE_BETTER:
            return Verdict.IMPROVED, change
        if change is Why.VALUE_WORSE:
            return Verdict.WORSE, change
        return Verdict.UNCHANGED, Why.WITHIN_TOLERANCE
    raise ValueError("比較行には少なくとも一方の検出が必要です")


@dataclass(frozen=True)
class ComparisonRow:
    rule_id: str
    title: str
    subject: str
    identity: Optional[str]
    headline: Optional[Headline]
    threshold: Optional[float]
    before: SideState
    after: SideState
    paired_by_name: bool = False
    # The after process's identity when it is not ``identity`` (paired by name).
    after_identity: Optional[str] = None

    def __post_init__(self) -> None:
        if not (isinstance(self.before, Detected) or isinstance(self.after, Detected)):
            raise ValueError("比較行には少なくとも一方の検出が必要です")

    def _classified(self) -> tuple[Verdict, Why]:
        # The same name with another command line may be another program.
        if self.paired_by_name:
            return Verdict.NOT_EVALUABLE, Why.PAIRED_BY_NAME
        return classify(self.before, self.after, self.threshold)

    @property
    def verdict(self) -> Verdict:
        return self._classified()[0]

    @property
    def why(self) -> Why:
        return self._classified()[1]

    @property
    def label(self) -> str:
        if self.why in (Why.BELOW_THRESHOLD, Why.ABOVE_THRESHOLD):
            return f"{self.verdict.label} ({self.why.label})"
        return self.verdict.label

    @property
    def remaining(self) -> Optional[Severity]:
        """The severity of the problem that the after period still shows.

        None when the problem is gone or cannot be judged.  A measured value
        that did not fall, or that stays at or above the threshold while the
        rule declines to fire (low R²), still counts as the before problem.
        """
        if isinstance(self.after, Detected):
            return self.after.severity
        if isinstance(self.before, Detected) and (
            self.verdict in (Verdict.UNCHANGED, Verdict.WORSE)
            or self.why is Why.ABOVE_THRESHOLD
        ):
            return self.before.severity
        return None


class SideName(str, Enum):
    BEFORE = "before"
    AFTER = "after"

    @property
    def label(self) -> str:
        return "修正前" if self is SideName.BEFORE else "修正後"


@dataclass(frozen=True)
class Evaluated:
    window: Window
    # First and last raw sample in the window; None when it holds none.
    raw: Optional[tuple[float, float]]
    diagnosis: Diagnosis
    # rule ID -> ``Rule.judged_subjects`` (None for a rule about the host).
    judged: Mapping[str, Optional[set[str]]] = field(default_factory=dict)

    @property
    def raw_hours(self) -> float:
        return self.window.observed_hours_between(*self.raw) if self.raw else 0.0


def raw_bounds_in(store: Storage, window: Window) -> Optional[tuple[float, float]]:
    return store.time_bounds("sys_samples", window.start_ts, window.end_ts)


def raw_hours_in(store: Storage, window: Window) -> float:
    raw = raw_bounds_in(store, window)
    return window.observed_hours_between(*raw) if raw else 0.0


def partial_raw_rules(diag: Diagnosis, window: Window, raw_hours: float) -> list[str]:
    """Empty unless the raw rows cover part, not all, of *window*."""
    if not 0 < raw_hours < window.observed_hours - _MINUTE_IN_HOURS:
        return []
    return [
        rid
        for rid in diag.evaluated_rules
        if (cls := get_rule(rid)) and set(cls.requires_rows) & set(RAW_TABLES)
    ]


def period_notes(store: Storage, diag: Diagnosis, *, chosen: bool) -> list[str]:
    """Say what the diagnosed period leaves out, for the quality notes."""
    window = diag.window
    if window is None:
        return []
    notes = []
    hours = window.observed_hours
    recorded = store.system_bounds()
    if not chosen and recorded and recorded[0] < window.start_ts - 60:
        notes.append(
            f"記録は {local_minute(recorded[0])} からありますが、診断したのは"
            f"生データの残る {local_minute(window.start_ts)} 以降の"
            f" {hours:.1f} 時間です。それより前も診断するには --since を"
            "指定してください (期間が長いほど時間とメモリを使います)。"
        )
    raw_hours = raw_hours_in(store, window)
    raw_rules = partial_raw_rules(diag, window, raw_hours)
    if raw_rules:
        notes.append(
            f"期間 {hours:.1f} 時間のうち生データがあるのは"
            f" {raw_hours:.1f} 時間です。{', '.join(raw_rules)} は"
            "生データのある範囲だけで評価しました。"
        )
    return notes


@dataclass(frozen=True)
class Side:
    name: SideName
    db: Path
    hostname: Optional[str]
    schema_version: Optional[str]
    recording_config: Optional[str]
    requested: Period
    result: Optional[Evaluated]


class NoteKind(str, Enum):
    HOSTNAME_DIFFERS = "hostname_differs"
    SCHEMA_DIFFERS = "schema_differs"
    RECORDING_CONFIG_DIFFERS = "recording_config_differs"
    RAW_PARTIAL = "raw_partial"
    NOT_COMPARABLE = "not_comparable"
    CONFIG_FALLBACK = "config_fallback"


@dataclass(frozen=True)
class Note:
    kind: NoteKind
    side: Optional[SideName] = None
    detail: Mapping[str, Any] = field(default_factory=dict)

    @property
    def message(self) -> str:
        d = self.detail
        if self.kind is NoteKind.HOSTNAME_DIFFERS:
            return (
                f"記録ホストが異なります (修正前: {d['before']} / 修正後: {d['after']})"
            )
        if self.kind is NoteKind.SCHEMA_DIFFERS:
            return (
                f"DB の形式が異なります (修正前: 版 {d['before']} / 修正後: 版 {d['after']})。"
                "古い版の記録には無い項目があり、一部のルールの結果に影響することがあります"
            )
        if self.kind is NoteKind.RECORDING_CONFIG_DIFFERS:
            return (
                "記録時の設定が異なります。"
                "サンプリング間隔などの違いが値に影響することがあります"
            )
        if self.kind is NoteKind.NOT_COMPARABLE:
            return (
                f"{', '.join(d['rules'])} は、どちらの期間も記録時間が足りず"
                "評価できていません。問題が無いとは言えません"
            )
        if self.kind is NoteKind.CONFIG_FALLBACK:
            return str(d["message"])
        side = self.side.label if self.side else ""
        return (
            f"{side}の期間のうち生データがあるのは {d['raw_hours']:.1f} /"
            f" {d['span_hours']:.1f} 時間です。{', '.join(d['rules'])} は"
            "生データのある範囲だけで評価しました"
        )


@dataclass(frozen=True)
class Comparison:
    before: Side
    after: Side
    rows: tuple[ComparisonRow, ...]
    notes: tuple[Note, ...]

    def verdict_counts(self) -> dict[Verdict, int]:
        return {v: sum(1 for r in self.rows if r.verdict is v) for v in Verdict}

    @property
    def blocked_rows(self) -> tuple[ComparisonRow, ...]:
        """The before problems (warning or worse) that cannot be judged after."""
        return tuple(
            r
            for r in self.rows
            if r.verdict is Verdict.NOT_EVALUABLE
            and isinstance(r.before, Detected)
            and r.before.severity is not Severity.INFO
        )

    @property
    def not_comparable(self) -> bool:
        """No row to speak of, and rules that neither period was long enough to run."""
        return any(n.kind is NoteKind.NOT_COMPARABLE for n in self.notes)

    @property
    def hours_to_judge(self) -> Optional[float]:
        """How long the after period must still be recorded for those rules to run.

        The longest wait among the rules that blocked the verdict; once the after
        recording is that long they run on one side at least, and the comparison
        speaks for them.  None when no rule blocks it, or the period is over.
        """
        rules = {
            rule
            for n in self.notes
            if n.kind is NoteKind.NOT_COMPARABLE
            for rule in n.detail["rules"]
        }
        if self.after.result is None:
            return None
        waits = [
            r.remaining_hours
            for r in self.after.result.diagnosis.skipped_rules
            if r.part is None and r.rule_id in rules and r.within is None
        ]
        return max(waits, default=None)

    @property
    def after_is_over(self) -> bool:
        """Whether recording on leaves the after period as short as it is."""
        return self.after.result is not None and any(
            r.within is not None for r in self.after.result.diagnosis.skipped_rules
        )


def _to_record(rule: SkippedRule) -> str:
    """How much longer to record; nothing when that does not lengthen the period."""
    return f"、あと {rule.remaining_hours:.1f} 時間" if rule.within is None else ""


def _rule_gap(side: Side, rule_id: str) -> Optional[Unknown]:
    if side.result is None or side.result.diagnosis.no_data:
        return Unknown(Why.NO_DATA, "期間内に記録がありません")
    diag = side.result.diagnosis
    for r in diag.skipped_rules:
        if r.rule_id == rule_id and r.part is None:
            return Unknown(
                Why.TOO_SHORT,
                f"記録が {diag.quality.span_hours:.1f} 時間のため未評価"
                f" ({r.required_hours:.1f} 時間必要{_to_record(r)})",
            )
    for r in diag.uncovered_rules:
        if r.rule_id == rule_id:
            if r.reason is CoverageGap.SCHEMA_MISSING:
                return Unknown(Why.SCHEMA_MISSING, r.detail)
            if r.reason is CoverageGap.NOT_OBSERVED:
                return Unknown(Why.NOT_OBSERVED, r.detail)
            hint = (
                " (生データは保持期間を過ぎると削除されます)"
                if set(r.missing) & set(RAW_TABLES)
                else ""
            )
            return Unknown(Why.NOT_RECORDED, r.detail + hint)
    if rule_id in diag.errored_rules:
        return Unknown(Why.RULE_ERRORED, "ルールの実行中にエラーが発生しました")
    return None


def _waiting_part(side: Side, rule_id: str, subject: str) -> Optional[SkippedRule]:
    """The part of *rule_id* left unjudged for *subject* by a too short recording."""
    if side.result is None:
        return None
    return next(
        (
            r
            for r in side.result.diagnosis.skipped_rules
            if r.rule_id == rule_id and r.part is not None and r.subject == subject
        ),
        None,
    )


def _measured_state(gap: Optional[Unknown], m: Optional[Measurement]) -> SideState:
    if gap is not None:
        return gap
    if m is None:
        return Unknown(
            Why.SUBJECT_NOT_OBSERVED,
            "期間内にこの対象の測定値がありません (停止中・記録が短い等)",
        )
    if m.finding is not None:
        # A count that reached its limit grows no more, which is no improvement.
        value = None if m.finding.evidence.get("at_limit") else m.observation.value
        return Detected(m.finding.severity, 1, value, m.finding)
    return Clear(m.observation.value, dict(m.observation.evidence))


def _badness(m: Measurement) -> tuple[int, float]:
    severity = m.finding.severity if m.finding else None
    return (_SEVERITY_RANK[severity] if severity else -1, m.observation.value)


def _pair(
    before: list[Measurement], after: list[Measurement]
) -> list[tuple[Optional[Measurement], Optional[Measurement]]]:
    def key(m: Measurement) -> tuple[str, Optional[str]]:
        return m.observation.subject, m.observation.identity

    # The processes of one program (side-by-side workers) are measured one by
    # one, and the program is as bad as its worst process: sorted mildest
    # first, the worst one is the last written under the program's key.
    b_by = {key(m): m for m in sorted(before, key=_badness)}
    a_by = {key(m): m for m in sorted(after, key=_badness)}
    pairs: list[tuple[Optional[Measurement], Optional[Measurement]]] = [
        (b_by[k], a_by[k]) for k in b_by if k in a_by
    ]
    b_left = [m for k, m in b_by.items() if k not in a_by]
    a_left = [m for k, m in a_by.items() if k not in b_by]
    for name in dict.fromkeys(m.observation.subject for m in b_left + a_left):
        bs = [m for m in b_left if m.observation.subject == name]
        as_ = [m for m in a_left if m.observation.subject == name]
        if len(bs) == 1 and len(as_) == 1:
            pairs.append((bs[0], as_[0]))
        else:
            pairs.extend((m, None) for m in bs)
            pairs.extend((None, m) for m in as_)
    return pairs


def _measured_rows(
    rule_id: str,
    cls: type[MeasuredRule],
    before: Side,
    after: Side,
    config: "ProcdiagConfig",
) -> list[ComparisonRow]:
    rule, _ = configure_rule(cls, config)
    threshold = float(getattr(rule, cls.headline.threshold))
    gaps = (_rule_gap(before, rule_id), _rule_gap(after, rule_id))
    sides = [
        s.result.diagnosis.measurements.get(rule_id, []) if s.result else []
        for s in (before, after)
    ]
    rows = []
    for b, a in _pair(*sides):
        if not ((b and b.finding) or (a and a.finding)):
            continue
        shown = b or a
        paired = bool(b and a and b.observation.identity != a.observation.identity)
        rows.append(
            ComparisonRow(
                rule_id=rule_id,
                title=cls.title,
                subject=shown.observation.subject,
                identity=shown.observation.identity,
                headline=cls.headline,
                threshold=threshold,
                before=_measured_state(gaps[0], b),
                after=_measured_state(gaps[1], a),
                paired_by_name=paired,
                after_identity=a.observation.identity if paired and a else None,
            )
        )
    return rows


def _side_findings(side: Side) -> list[Finding]:
    if side.result is None:
        return []
    diag = side.result.diagnosis
    return diag.findings + diag.folded


def _span_hours(side: Side) -> float:
    return side.result.window.observed_hours if side.result else 0.0


def _reads_raw_only(rule_id: str) -> bool:
    cls = get_rule(rule_id)
    tables = {name.partition(".")[0] for name in cls.requires_rows} if cls else set()
    return bool(tables) and tables <= set(RAW_TABLES)


def _raw_expired(side: Side, rule_id: str) -> bool:
    """Whether *rule_id* saw less than the whole of *side* for lack of raw rows."""
    res = side.result
    return (
        res is not None
        and _reads_raw_only(rule_id)
        and res.raw_hours < res.window.observed_hours - _MINUTE_IN_HOURS
    )


def _blind(side: Side, rule_id: str) -> list[Unobserved]:
    """The parts of *side* in which the recording could not feed *rule_id*."""
    cls = get_rule(rule_id)
    if side.result is None or cls is None:
        return []
    periods = [
        p
        for p in side.result.diagnosis.unobserved
        if p.capability in cls.requires_observed
    ]
    if _raw_expired(side, rule_id) and side.result.raw:
        kept = Window(*side.result.raw)
        return [part for p in periods if (part := p.within(kept))]
    return periods


def _observed_hours(side: Side, rule_id: str) -> float:
    """The hours of *side* in which *rule_id* could have seen its problem."""
    if side.result is None:
        return 0.0
    hours = side.result.raw_hours if _raw_expired(side, rule_id) else _span_hours(side)
    return hours - unobserved_hours(_blind(side, rule_id), side.result.window)


def _about(finding: Finding) -> str:
    """What *finding* is about: the folder, where its subject is only the mount."""
    return finding.evidence.get("path") or finding.subject


def _not_judged(side: Side, rule_id: str, subject: str) -> bool:
    """Whether *side* leaves open what became of *subject*."""
    if side.result is None:
        return False
    judged = side.result.judged.get(rule_id)
    if judged is None:
        # The notes of such a rule do not say which subject they leave open.
        return rule_id in side.result.diagnosis.unjudged_parts
    return subject not in judged


_NOT_SAID = {
    SideName.AFTER: "直ったとは言えません",
    SideName.BEFORE: "無かったとは言えません",
}


def _plain_state(
    side: Side, other: Side, rule_id: str, subject: str, *, at_split: bool
) -> SideState:
    gap = _rule_gap(side, rule_id)
    if gap is not None:
        return gap
    hits = [
        f for f in _side_findings(side) if f.rule_id == rule_id and _about(f) == subject
    ]
    if hits:
        worst = max(hits, key=lambda f: _SEVERITY_RANK[f.severity])
        return Detected(worst.severity, len(hits), None, worst)
    if _not_judged(side, rule_id, subject):
        if side.result.judged.get(rule_id) is None:
            why = f"理由は「{side.name.label}の未評価」にあります"
        else:
            why = (
                "外したディスク、読み取り専用のままのディスク、記録の対象から外した"
                "フォルダ、読めない・走査が終わらないフォルダなど"
            )
        return Unknown(
            Why.SUBJECT_NOT_OBSERVED,
            f"{side.name.label}の期間では {subject} を判定できていません"
            f" ({why})。検出が無くても{_NOT_SAID[side.name]}",
        )
    # A problem that comes a few times a day can miss a shorter period by
    # chance, so no finding there says nothing against the other period's;
    # neither does a part the recording could not observe.
    mine, theirs = _observed_hours(side, rule_id), _observed_hours(other, rule_id)
    expired = _raw_expired(side, rule_id)
    if covers(mine + (_RAW_PURGE_HOURS if expired else 0.0), theirs):
        waiting = _waiting_part(side, rule_id, subject)
        if waiting is None:
            return Clear(None)
        return Unknown(
            Why.TOO_SHORT,
            f"{side.name.label}の期間では {subject} の{waiting.part}がまだ判定できていません"
            f" ({waiting.required_hours:g} 時間の記録が必要{_to_record(waiting)})。"
            f"検出が無くても{_NOT_SAID[side.name]}",
        )
    blind = _blind(side, rule_id)
    if blind:
        labels = "、".join(dict.fromkeys(p.capability.label for p in blind))
        return Unknown(
            Why.NOT_OBSERVED,
            f"{side.name.label}の期間のうち {labels} を観測できたのは {mine:.1f} 時間で、"
            f"{other.name.label}の {theirs:.1f} 時間より短いため、検出が無くても"
            + _NOT_SAID[side.name],
        )
    if expired:
        way = "retention.raw を延ばして記録する"
        if not at_split:
            way = f"--before / --after で両方の期間の長さをそろえるか、{way}"
        return Unknown(
            Why.NOT_RECORDED,
            f"このルールは生データで判定します。{side.name.label}の期間で生データが"
            f"残っているのは {mine:.1f} 時間で、{other.name.label}の {theirs:.1f} 時間より"
            f"短いため、検出が無くても{_NOT_SAID[side.name]} ({way}と比べられます)",
        )
    if side.name is SideName.AFTER:
        wait = f"あと {max(theirs - mine, 0.1):.1f} 時間記録"
        if at_split:  # --at fixes the before period; --before cannot go with it
            way = f"{wait}してください"
        else:
            way = f"{wait}するか、--before で修正前を修正後と同じ長さに絞ってください"
        return Unknown(
            Why.TOO_SHORT,
            f"修正後の期間 {mine:.1f} 時間は修正前の {theirs:.1f} 時間より短いため、"
            f"検出が無くても直ったとは言えません ({way})",
        )
    return Unknown(
        Why.TOO_SHORT,
        f"修正前の期間 {mine:.1f} 時間は修正後の {theirs:.1f} 時間より短いため、"
        "修正前に無かったとは言えません",
    )


def _waiting_rules(side: Side) -> list[str]:
    """The rules *side* was too short to run at all."""
    if side.result is None:
        return []
    return [r.rule_id for r in side.result.diagnosis.skipped_rules if r.part is None]


def _settings(recording_config: str) -> Any:
    """What the config says about the recording; where the DB lies does not count."""
    try:
        config = json.loads(recording_config)
    except ValueError:
        return recording_config
    if isinstance(config, dict):
        config.pop("db_path", None)
    return config


def _note_list(before: Side, after: Side, *, has_rows: bool) -> list[Note]:
    notes = [
        Note(kind, detail={"before": b, "after": a})
        for kind, b, a in (
            (NoteKind.HOSTNAME_DIFFERS, before.hostname, after.hostname),
            (NoteKind.SCHEMA_DIFFERS, before.schema_version, after.schema_version),
        )
        if b is not None and a is not None and b != a
    ]
    configs = (before.recording_config, after.recording_config)
    if None not in configs and _settings(configs[0]) != _settings(configs[1]):
        notes.append(Note(NoteKind.RECORDING_CONFIG_DIFFERS))
    # With a row, the comparison says what happened to that problem.  With
    # none, "nothing found" holds for the rules that ran, and a rule neither
    # period could run says nothing about either.
    after_waiting = set(_waiting_rules(after))
    waiting = [r for r in _waiting_rules(before) if r in after_waiting]
    if waiting and not has_rows:
        notes.append(Note(NoteKind.NOT_COMPARABLE, detail={"rules": waiting}))
    fallbacks = dict.fromkeys(
        message
        for side in (before, after)
        if side.result
        for message in side.result.diagnosis.config_notes
    )
    notes.extend(
        Note(NoteKind.CONFIG_FALLBACK, detail={"message": m}) for m in fallbacks
    )
    for side in (before, after):
        res = side.result
        if res is None:
            continue
        raw_rules = partial_raw_rules(res.diagnosis, res.window, res.raw_hours)
        if raw_rules:
            notes.append(
                Note(
                    NoteKind.RAW_PARTIAL,
                    side.name,
                    {
                        "raw_hours": res.raw_hours,
                        "span_hours": res.window.observed_hours,
                        "rules": raw_rules,
                    },
                )
            )
    return notes


def build_comparison(
    before: Side, after: Side, config: "ProcdiagConfig", *, at_split: bool = False
) -> Comparison:
    rows: list[ComparisonRow] = []
    measured = {
        rid
        for side in (before, after)
        if side.result
        for rid in side.result.diagnosis.measurements
    }
    for rule_id in sorted(measured):
        cls = get_rule(rule_id)
        rows.extend(_measured_rows(rule_id, cls, before, after, config))
    plain_keys = dict.fromkeys(
        (f.rule_id, _about(f))
        for side in (before, after)
        for f in _side_findings(side)
        if f.rule_id not in measured
    )
    for rule_id, subject in plain_keys:
        cls = get_rule(rule_id)
        rows.append(
            ComparisonRow(
                rule_id=rule_id,
                title=cls.title if cls else rule_id,
                subject=subject,
                identity=None,
                headline=None,
                threshold=None,
                before=_plain_state(before, after, rule_id, subject, at_split=at_split),
                after=_plain_state(after, before, rule_id, subject, at_split=at_split),
            )
        )
    order = list(Verdict)
    rows.sort(key=lambda r: (order.index(r.verdict), r.rule_id, r.subject))
    return Comparison(
        before,
        after,
        tuple(rows),
        tuple(_note_list(before, after, has_rows=bool(rows))),
    )


def exit_code(cmp: Comparison, *, exit_zero_on_info: bool = False) -> int:
    """The documented code (priority 1 > 3 > 2 > 0).

    1: a warning/critical problem remains or appeared after the fix
       (see :attr:`ComparisonRow.remaining`).
    3: a side has no data, a warning/critical before finding cannot be
       judged after (record longer, or within raw retention), or nothing was
       found and neither period was long enough to run some rule.
    2: only info problems remain after (0 with ``exit_zero_on_info``).
    """
    remaining = [r.remaining for r in cmp.rows if r.remaining is not None]
    if any(s is not Severity.INFO for s in remaining):
        return 1
    if cmp.before.result is None or cmp.after.result is None:
        return 3
    if cmp.blocked_rows or cmp.not_comparable:
        return 3
    if remaining and not exit_zero_on_info:
        return 2
    return 0


def _evaluate_side(
    name: SideName,
    store: Storage,
    period: Period,
    engine: Engine,
    only: Optional[list[str]],
    skip: Optional[list[str]],
) -> Side:
    with _naming(store.path):
        meta = store.meta()
        bounds = store.system_bounds(period.since, before=period.until)
        result = None
        if bounds is not None:
            diag = engine.run(store, only=only, skip=skip, window=Window(*bounds))
            window = diag.window or Window(*bounds)
            judged = {
                rule_id: configure_rule(cls, engine.config)[0].judged_subjects(
                    store, window
                )
                for rule_id in diag.evaluated_rules
                if (cls := get_rule(rule_id))
            }
            result = Evaluated(window, raw_bounds_in(store, window), diag, judged)
    return Side(
        name=name,
        db=store.path,
        hostname=meta.get("hostname"),
        schema_version=meta.get("schema_version"),
        recording_config=meta.get("config"),
        requested=period,
        result=result,
    )


@contextmanager
def _naming(db: Path) -> Iterator[None]:
    """Let an sqlite error say which DB of the comparison raised it (``exc.db``)."""
    try:
        yield
    except sqlite3.DatabaseError as exc:
        exc.db = db  # type: ignore[attr-defined]
        raise


def _open(stack: ExitStack, db: Path) -> Storage:
    try:
        with _naming(db):
            return stack.enter_context(Storage(db, read_only=True))
    except StorageVersionError as exc:
        raise CompareError(f"{db}: {exc}") from exc


def run_compare(
    config: "ProcdiagConfig",
    request: CompareRequest,
    *,
    only: Optional[list[str]] = None,
    skip: Optional[list[str]] = None,
    verbose: bool = False,
) -> Comparison:
    """Diagnose both periods with the same rules and thresholds, then compare.

    Raises :class:`CompareError` for overlapping periods in one DB and for a
    DB written by a newer procdiag.  Read-only throughout.
    """
    engine = Engine(config, verbose=verbose)
    if isinstance(request, SplitRequest):
        before_db = after_db = request.db
    else:
        before_db, after_db = request.before_db, request.after_db
    same_db = before_db.resolve() == after_db.resolve()
    if same_db and isinstance(request, PeriodsRequest):
        check_order(request.before, request.after)
    with ExitStack() as stack:
        after_store = _open(stack, after_db)
        before_store = after_store if same_db else _open(stack, before_db)
        if isinstance(request, SplitRequest):
            after = _evaluate_side(
                SideName.AFTER,
                after_store,
                Period(request.at, None),
                engine,
                only,
                skip,
            )
            # Hours recorded, as the verdicts count them: a gap in the after
            # period does not make the period before it longer.
            recorded = after.result.window.observed_hours if after.result else 0.0
            hours = max(recorded, engine.required_hours(only=only, skip=skip))
            before_period = Period(request.at - hours * 3600.0, request.at)
        else:
            after = _evaluate_side(
                SideName.AFTER, after_store, request.after, engine, only, skip
            )
            before_period = request.before
        before = _evaluate_side(
            SideName.BEFORE, before_store, before_period, engine, only, skip
        )
    return build_comparison(
        before, after, config, at_split=isinstance(request, SplitRequest)
    )
