"""Core output types: Finding, Diagnosis, and their supporting enumerations.

A rule never decides *how* to fix a problem; it records *what* was detected.
Interpretation flows from storage → diagnosis → report without coupling the
layers together.  Keeping data classes here, separate from rule logic, mirrors
the netdiag pattern of ``core/result.py`` holding ``CheckResult`` and
``Status`` away from ``core/probe.py``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Iterable, Optional


class Severity(str, Enum):
    """Diagnosis severity level.

    ``str`` mix-in so the value serialises to plain JSON and compares to
    string literals without an extra ``.value`` call.
    """

    INFO = "info"
    WARNING = "warning"
    CRITICAL = "critical"

    @property
    def symbol(self) -> str:
        """Single character representing the severity (terminal output)."""
        return {
            Severity.INFO: "ℹ",
            Severity.WARNING: "⚠",
            Severity.CRITICAL: "✘",
        }[self]


class Confidence(str, Enum):
    """How strongly the evidence supports the finding."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


@dataclass
class Window:
    """The observation period a rule evaluated.

    ``holes`` are the stretches inside it where nothing was recorded (the PC
    was off, the recorder stopped, the clock jumped), oldest first and
    disjoint.  They are not observed time.
    """

    start_ts: float
    end_ts: float
    holes: tuple[tuple[float, float], ...] = ()

    @property
    def span_hours(self) -> float:
        """Length of the window in hours, holes included."""
        return (self.end_ts - self.start_ts) / 3600.0

    @property
    def observed_hours(self) -> float:
        """Hours actually recorded: the span less the holes."""
        return self.span_hours - sum(end - start for start, end in self.holes) / 3600.0

    def observed_hours_between(self, start: float, end: float) -> float:
        """Hours recorded in ``[start, end]``: its length less the holes in it."""
        holes = sum(max(0.0, min(b, end) - max(a, start)) for a, b in self.holes)
        return (end - start - holes) / 3600.0


# The span from the first row to the last falls short of the time recorded:
# a period [X, X+6h) holds rows up to one step before X+6h, rollup rows carry
# the start of their minute, and the minute in progress at stop is never
# rolled up.  Together that stays under two minutes.
_SPAN_ALLOWANCE_HOURS = 2 / 60


def covers(span_hours: float, hours: float) -> bool:
    """Whether an observed span is long enough for a requirement of *hours*."""
    # Spans between minute-stamped rows land exactly on the allowance, where
    # float error in hours would decide the tie, so compare in microseconds.
    return round((span_hours + _SPAN_ALLOWANCE_HOURS - hours) * 3600, 6) >= 0


@dataclass
class Finding:
    """One diagnosed problem, as defined in design doc §6.1.

    ``evidence`` must be JSON-serialisable so the JSON report can embed it
    verbatim.  ``to_dict`` expands enums to their ``.value`` strings so callers
    do not need to handle the Enum type.
    """

    rule_id: str  # e.g. "MEM-LEAK-01"
    severity: Severity
    subject: str  # process name / unit name / mount-point
    summary: str  # one-line summary (Japanese)
    evidence: dict  # JSON-serialisable backing data
    detected_at: tuple[float, float]  # (start_ts, end_ts)
    confidence: Confidence
    related: list[str] = field(default_factory=list)  # folded Finding IDs
    proposal: str = ""  # proposal text (diagnosis/proposals.py)
    folded: list["Finding"] = field(default_factory=list)  # the Findings themselves

    def to_dict(self) -> dict[str, Any]:
        """Return a plain-dict representation with Enum values expanded."""
        return {
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "subject": self.subject,
            "summary": self.summary,
            "evidence": self.evidence,
            "detected_at": list(self.detected_at),
            "confidence": self.confidence.value,
            "related": list(self.related),
            "proposal": self.proposal,
            "folded": [f.to_dict() for f in self.folded],
        }


@dataclass
class ObservationQuality:
    """Quality metadata for the observation window (design doc §7.2).

    Included in every report so readers know how much to trust the findings.
    """

    span_hours: float = 0.0
    gap_seconds: float = 0.0  # total recorder gap (job-late) delay in seconds
    # None = not measured in the window (shown as 未計測, JSON null), never 0.
    missing_io_pct: Optional[float] = None  # fraction of proc rows with no io_counters
    self_cpu_avg: Optional[float] = None
    self_cpu_max: Optional[float] = None
    throttle_events: int = 0
    notes: list[str] = field(default_factory=list)  # demotion reasons etc.

    def to_dict(self) -> dict[str, Any]:
        """Return a plain-dict representation."""
        return {
            "span_hours": self.span_hours,
            "gap_seconds": self.gap_seconds,
            "missing_io_pct": self.missing_io_pct,
            "self_cpu_avg": self.self_cpu_avg,
            "self_cpu_max": self.self_cpu_max,
            "throttle_events": self.throttle_events,
            "notes": list(self.notes),
        }


# ``SkippedRule.within`` of a period the user chose, and of the raw samples.
CHOSEN_PERIOD = "選んだ期間"
RAW_PERIOD = "生データの残る期間"


@dataclass
class SkippedRule:
    """A selected rule, or a part of one, that the recording is too short to judge.

    Without ``part`` the whole rule did not run.  With ``part`` the rule ran
    and judged what the recording supports, but left *part* (a forecast that
    needs more hours of one mount, say) unjudged for ``subject``, so the host
    is not yet cleared of what that part looks for.

    ``within`` names the period that has to hold ``required_hours`` when
    recording on may never get there: one the user chose that is over, or one
    whose oldest hours drop out as new ones are recorded.  ``remaining_hours`` is
    then what is missing now, not how long to wait.
    """

    rule_id: str
    title: str
    required_hours: float  # minimum observation the rule (or part) needs
    remaining_hours: float  # how much longer to record before it can run
    part: Optional[str] = None  # what the rule left unjudged; None for all of it
    subject: Optional[str] = None  # what *part* is unjudged for (a mount point)
    within: Optional[str] = None  # the period that is too short; None: wait for it

    @property
    def wait(self) -> str:
        """How long to record, or which period is too short if that may not help."""
        if self.within is None:
            return f"あと {self.remaining_hours:.1f}h"
        recorded = max(self.required_hours - self.remaining_hours, 0.0)
        return (
            f"{self.within}に {self.required_hours:.1f}h 必要、記録は {recorded:.1f}h"
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a plain-dict representation."""
        return {
            "rule_id": self.rule_id,
            "title": self.title,
            "required_hours": self.required_hours,
            "remaining_hours": self.remaining_hours,
            "part": self.part,
            "subject": self.subject,
            "within": self.within,
        }


@dataclass(frozen=True)
class Headline:
    """What a measured rule's ``Observation.value`` means, for people.

    Lower values are better for every measured rule.  ``threshold`` names the
    tunable that ``judge`` compares the value against, so a reader of the
    value (``compare``) takes the configured threshold from the rule itself.
    """

    label: str
    unit: str
    threshold: str
    digits: int = 1


@dataclass(frozen=True)
class Observation:
    """One subject's measured value over a window, before any threshold.

    ``identity`` tells two subjects with the same name apart across DBs
    (the process's cmdline hash); None for host-wide subjects.  ``evidence``
    is JSON-serialisable and carries what ``judge`` needs (r2, n, ...).
    """

    subject: str
    identity: Optional[str]
    value: float
    evidence: dict


@dataclass(frozen=True)
class Measurement:
    observation: Observation
    finding: Optional[Finding]


class Capability(str, Enum):
    """Something a recording may have been unable to observe on its host."""

    PSI = "psi"
    CGROUP_V2 = "cgroup_v2"
    KERNEL_LOG = "kernel_log"
    SYSTEMD = "systemd"
    THERMAL = "thermal"
    SESSIONS = "sessions"

    @property
    def label(self) -> str:
        return _CAPABILITY_LABELS[self]


_CAPABILITY_LABELS = {
    Capability.PSI: "PSI (/proc/pressure)",
    Capability.CGROUP_V2: "cgroup v2",
    Capability.KERNEL_LOG: "カーネルログ",
    Capability.SYSTEMD: "systemd のサービス",
    Capability.THERMAL: "温度センサ・CPU クロック",
    Capability.SESSIONS: "記録の開始・停止",
}


@dataclass(frozen=True)
class Unobserved:
    """A period ``[start_ts, end_ts)`` in which *capability* was not observed.

    ``reason`` says why, in the words of the recorder that could not.
    """

    capability: Capability
    reason: str
    start_ts: float
    end_ts: float

    def within(self, window: Window) -> Optional["Unobserved"]:
        """The part inside *window*, or None when there is none."""
        lo = max(self.start_ts, window.start_ts)
        hi = min(self.end_ts, window.end_ts)
        if lo < hi or self.start_ts <= lo == hi < self.end_ts:
            return replace(self, start_ts=lo, end_ts=hi)
        return None


def unobserved_hours(periods: Iterable[Unobserved], window: Window) -> float:
    """Recorded hours of *window* that *periods* cover, overlaps counted once.

    The window's holes are not recorded time, so a period spanning one only
    counts the hours around it.
    """
    hours, reached = 0.0, -math.inf
    for p in sorted(periods, key=lambda p: p.start_ts):
        lo = max(p.start_ts, reached)
        if p.end_ts > lo:
            hours += window.observed_hours_between(lo, p.end_ts)
        reached = max(reached, p.end_ts)
    return hours


def blind_throughout(periods: list[Unobserved], window: Window) -> bool:
    """Whether *periods* (already cut to *window*) leave none of it observed."""
    return bool(periods) and (
        unobserved_hours(periods, window) >= window.observed_hours - 1e-9
    )


class CoverageGap(str, Enum):
    SCHEMA_MISSING = "schema_missing"
    NOT_RECORDED = "not_recorded"
    NOT_OBSERVED = "not_observed"


@dataclass
class UncoveredRule:
    """A selected rule that was not run because its input data is missing.

    ``missing`` names the tables (or ``table.column``) behind ``reason``, or
    for ``NOT_OBSERVED`` the :class:`Capability` values the recording lacked.
    Unlike :class:`SkippedRule`, recording longer does not help.
    """

    rule_id: str
    title: str
    reason: CoverageGap
    missing: tuple[str, ...]

    @property
    def detail(self) -> str:
        names = ", ".join(self.missing)
        if self.reason is CoverageGap.SCHEMA_MISSING:
            return f"DB の版が古く {names} がありません"
        if self.reason is CoverageGap.NOT_OBSERVED:
            labels = "、".join(Capability(n).label for n in self.missing)
            return f"記録時に {labels} を観測できませんでした"
        return f"期間内に {names} の記録がありません"

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "title": self.title,
            "reason": self.reason.value,
            "missing": list(self.missing),
        }


@dataclass
class Diagnosis:
    """Aggregated result of running all rules against the stored data.

    Mirrors the structure of ``netdiag.diagnosis.Diagnosis`` so report and CLI
    code can be written once and reused across both tools.
    """

    findings: list[Finding]
    healthy: bool
    reasoning: list[str] = field(default_factory=list)  # verbose trace
    quality: ObservationQuality = field(default_factory=ObservationQuality)
    no_data: bool = False  # True when the DB held no samples at all (see engine)
    window: Optional[Window] = None  # None when no_data
    # Rule coverage: a "healthy" verdict only speaks for the rules that ran.
    evaluated_rules: list[str] = field(default_factory=list)
    skipped_rules: list[SkippedRule] = field(default_factory=list)
    errored_rules: list[str] = field(default_factory=list)  # evaluate() raised
    uncovered_rules: list[UncoveredRule] = field(default_factory=list)
    # Rules that ran but left a part unjudged whatever the recording length
    # (``Rule.coverage_notes``): rule ID -> what it left out.
    unjudged_parts: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Thresholds of the config that a rule that ran did not use (they are also
    # in ``quality.notes``).
    config_notes: list[str] = field(default_factory=list)
    measurements: dict[str, list[Measurement]] = field(default_factory=dict)
    folded: list[Finding] = field(default_factory=list)
    # What the recording could not observe, cut to ``window``.
    unobserved: list[Unobserved] = field(default_factory=list)

    @property
    def fully_evaluated(self) -> bool:
        """True when every selected rule ran to completion."""
        return (
            not self.skipped_rules
            and not self.errored_rules
            and not self.uncovered_rules
            and not self.unjudged_parts
        )

    @property
    def primary(self) -> Finding | None:
        """The highest-priority finding, or None if the machine is healthy."""
        return self.findings[0] if self.findings else None
