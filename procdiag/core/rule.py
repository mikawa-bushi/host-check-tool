"""Rule base class, registry, and registration decorator.

Maps netdiag's ``core/probe.py`` Probe + registry pattern to the rule domain.
A Rule answers the question "is this pattern present in the recorded data?"
by querying Storage and returning a list of Findings.  Rules are stateless
and independent; the engine in ``diagnosis/engine.py`` runs them all (or a
filtered subset) against a Storage instance.
"""

from __future__ import annotations

import difflib
import re
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Tuple,
    Type,
    TypeVar,
    Union,
)

from .result import (
    Capability,
    Finding,
    Headline,
    Measurement,
    Observation,
    Severity,
    SkippedRule,
    Window,
)

if TYPE_CHECKING:
    # Avoid circular imports at runtime; both are only referenced in type hints.
    from ..config import ProcdiagConfig
    from ..storage import Storage


class Rule:
    """Base class for all diagnostic rules.

    Subclasses set the class-level attributes and implement ``evaluate``.
    The attributes mirror ``Probe`` in netdiag: they are surfaced verbatim
    by ``procdiag explain`` so operators learn the detection rationale and
    can reproduce the check manually.
    """

    rule_id: str = ""
    category: str = ""  # "memory" | "cpu" | "io_disk" | "leak"
    title: str = ""
    default_severity: Severity = Severity.WARNING
    min_observation_hours: float = 6.0  # prevent false positives on short runs
    what: str = ""  # what pattern is detected (Japanese)
    why: str = ""  # why this detection method (Japanese)
    manual_commands: list[str] = []
    # requires_schema: tables / "table.column" that must exist in the DB
    #   (event tables included).
    # requires_rows: sampled tables without whose rows in the window the rule
    #   cannot fire.  Never event tables (empty is their normal state) and
    #   never tables read only to attribute a finding.  Tables listed here must
    #   exist as well.
    #   A "table.column" entry needs a non-NULL value of that column there.
    # requires_observed: what the recorder must have been able to observe; a
    #   window in which no recording could is not evaluated.
    requires_schema: tuple[str, ...] = ()
    requires_rows: tuple[str, ...] = ()
    requires_observed: tuple[Capability, ...] = ()
    # How many days back from the last record a rule that does not read raw
    # samples may be judged on when nobody chose a period (Engine._widened).
    _look_back_days: ClassVar[int] = 2
    # Tunables for which 0 or less is meaningless: a cap of 0 hides every
    # finding.  An override of 0 or less is not used (``unusable_overrides``):
    # the rule keeps the default.  It is not refused, because procdiag 0.6 took
    # it and a refusal at start-up would stop a unit that ran before.
    positive_tunables: ClassVar[tuple[str, ...]] = ()

    @classmethod
    def tunables(cls) -> Dict[str, Union[int, float]]:
        """Numeric thresholds an operator may override, with their defaults.

        Every public int/float class attribute (inherited ones included, e.g.
        ``min_observation_hours``) is tunable through
        ``config.rules.overrides[<rule_id>]``; ``procdiag explain`` lists them.
        """
        names = {
            name
            for klass in cls.__mro__
            if klass is not object
            for name, value in vars(klass).items()
            if not name.startswith("_")
            and isinstance(value, (int, float))
            and not isinstance(value, bool)
        }
        return {name: getattr(cls, name) for name in sorted(names)}

    def configure(self, config: "ProcdiagConfig") -> None:
        """Apply operator settings from ``config`` before ``evaluate`` runs.

        The engine calls this once per run on every instantiated rule.  The
        base implementation copies ``config.rules.min_observation_hours`` onto
        a rule whose class keeps ``Rule.min_observation_hours`` and that has not
        set its own on the instance, then applies
        ``config.rules.overrides[self.rule_id]``; a rule with a dedicated
        setting in ``config.rules`` overrides this to copy that value first and
        then calls ``super()``, so an explicit override still wins.  Raises
        :class:`ValueError` for an unknown or ill-typed override (nothing is
        applied in that case).  An override of a ``positive_tunables`` entry
        that is 0 or less is skipped, and its default stays.
        """
        overrides = config.rules.overrides.get(self.rule_id, {})
        resolved = resolve_overrides(type(self), overrides)
        unusable = unusable_overrides(type(self), resolved)
        keeps_default = type(self).min_observation_hours == Rule.min_observation_hours
        if keeps_default and "min_observation_hours" not in vars(self):
            self.min_observation_hours = config.rules.min_observation_hours
        for name, value in resolved.items():
            if name not in unusable:
                setattr(self, name, value)

    def missing_rows(self, store: "Storage", window: Window) -> tuple[str, ...]:
        """Inputs beyond ``requires_rows`` the window has no rows of.

        Empty when the input is there.  A rule that needs particular rows of a
        table (one watched directory, a complete scan) overrides this, so a
        window without them is listed as not recorded instead of healthy.
        """
        return ()

    def pending_parts(self, store: "Storage", window: Window) -> list[SkippedRule]:
        """The parts of the rule that ran without judging in *window*, yet.

        Empty when it judged everything it looks at.  A rule that runs but
        has a part the recording is too short for (a forecast that needs more
        hours of a mount) overrides this and returns one :class:`SkippedRule`
        with ``part`` and ``subject`` for each.  The engine lists them with
        the rules it skipped, so a result without a finding is not read as
        healthy and says how long to record.
        """
        return []

    def coverage_notes(self, store: "Storage", window: Window) -> tuple[str, ...]:
        """What the rule ran without judging in *window*, whatever recording helps.

        Empty when it judged everything it looks at.  A rule that runs but
        cannot judge a part for another reason (a directory whose scans never
        finished) overrides this; the engine adds the notes of every rule that
        ran to the quality notes.
        """
        return ()

    def judged_subjects(self, store: "Storage", window: Window) -> Optional[set[str]]:
        """What the rule can clear in *window*: the mounts or folders it judged.

        None when the rule looks at the host as a whole.  ``compare`` asks this
        before it reads the absence of a finding as a problem solved: a disk
        that is unplugged now has no finding either.  A finding whose evidence
        has a ``path`` is looked up by that path, any other by its subject.
        """
        return None

    def recording_shortfall_hours(self, store: "Storage", window: Window) -> float:
        """Hours of further recording the rule needs beyond ``min_observation_hours``.

        0.0 when the recording is enough.  A rule whose input is not just
        long enough but also has to hold something specific (days observed
        long enough) overrides this, so a recording that cannot be judged is
        reported as not evaluable instead of healthy.
        """
        return 0.0

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        """Run the rule against *store* over *window*.

        Must return a list of :class:`Finding` objects (empty list = healthy).
        Subclasses implement this; the default raises to surface missing
        overrides during development.
        """
        raise NotImplementedError(
            f"ルール {self.__class__.__name__} は evaluate() を実装していません"
        )


class MeasuredRule(Rule):
    """A rule that measures every subject, then judges which are problems.

    ``observe`` returns one Observation per measurable subject with no
    threshold applied; ``judge`` turns one into a Finding or declines.
    ``evaluate`` is derived from the two and cannot be overridden, so the
    findings ``check`` prints and the values ``compare`` shows for a subject
    that no longer fires come from one computation.  A subject missing from
    ``observe`` means "not measurable here", never "fine".
    """

    headline: ClassVar[Headline]

    def __init_subclass__(cls, **kwargs: Any) -> None:
        super().__init_subclass__(**kwargs)
        overridden = {"evaluate", "assess"} & set(vars(cls))
        if overridden:
            raise TypeError(
                f"{cls.__name__}: MeasuredRule は {', '.join(sorted(overridden))}()"
                " を上書きできません (observe / judge を実装してください)"
            )
        headline = getattr(cls, "headline", None)
        if not isinstance(headline, Headline):
            raise TypeError(f"{cls.__name__}: headline を宣言してください")
        if headline.threshold not in cls.tunables():
            raise TypeError(
                f"{cls.__name__}: headline.threshold '{headline.threshold}'"
                " は調整可能なしきい値ではありません"
            )

    def observe(self, store: "Storage", window: Window) -> list[Observation]:
        """Measure every subject in *window*; no thresholds."""
        raise NotImplementedError(
            f"ルール {self.__class__.__name__} は observe() を実装していません"
        )

    def judge(
        self, store: "Storage", window: Window, obs: Observation
    ) -> Optional[Finding]:
        """The Finding for *obs* when it crosses this rule's thresholds, else None.

        May read *store* only to enrich a Finding that already fires.
        """
        raise NotImplementedError(
            f"ルール {self.__class__.__name__} は judge() を実装していません"
        )

    def assess(self, store: "Storage", window: Window) -> list[Measurement]:
        return [
            Measurement(obs, self.judge(store, window, obs))
            for obs in self.observe(store, window)
        ]

    def report(self, measured: list[Measurement]) -> list[Finding]:
        """The findings ``check`` shows for *measured*: each one that fires."""
        return [m.finding for m in measured if m.finding]

    def evaluate(self, store: "Storage", window: Window) -> list[Finding]:
        return self.report(self.assess(store, window))


def resolve_overrides(
    cls: Type[Rule], overrides: Mapping[str, float]
) -> Dict[str, Union[int, float]]:
    """Validate *overrides* against ``cls.tunables()`` and coerce their types.

    An int threshold (counts, minutes) only accepts a whole number.  Raises
    :class:`ValueError` (Japanese message) on the first invalid entry.
    """
    tunables = cls.tunables()
    resolved: Dict[str, Union[int, float]] = {}
    for name, value in overrides.items():
        if name not in tunables:
            raise ValueError(
                f"{cls.rule_id}: '{name}' は調整可能なしきい値ではありません"
                f" (調整可能: {', '.join(tunables)})"
            )
        if isinstance(tunables[name], int):
            if not float(value).is_integer():
                raise ValueError(
                    f"{cls.rule_id}: '{name}' は整数で指定してください: {value}"
                )
            resolved[name] = int(value)
        else:
            resolved[name] = float(value)
    return resolved


def unusable_overrides(
    cls: Type[Rule], overrides: Mapping[str, float]
) -> Dict[str, float]:
    """The *overrides* of ``cls.positive_tunables`` that are 0 or less (or NaN).

    ``inf`` is above 0: it still means "unbounded".
    """
    return {
        name: value
        for name, value in overrides.items()
        if name in cls.positive_tunables and not value > 0
    }


_R = TypeVar("_R", bound=Rule)


def configure_rule(cls: Type[_R], config: "ProcdiagConfig") -> Tuple[_R, Optional[str]]:
    """Instantiate *cls* with *config* applied; ``(rule, error)``.

    An invalid override (the CLI rejects those at start-up, library callers
    may not) leaves the rule at its defaults and is returned as *error* so the
    caller can say so instead of aborting.  So is a ``positive_tunables``
    override of 0 or less, which the CLI accepts: only that threshold keeps
    its default, and the rule's other overrides apply.
    """
    rule = cls()
    try:
        rule.configure(config)
    except ValueError as exc:
        return cls(), str(exc)
    unusable = unusable_overrides(cls, config.rules.overrides.get(cls.rule_id, {}))
    if not unusable:
        return rule, None
    tunables = cls.tunables()
    return rule, "。".join(
        f"{cls.rule_id}: {name} = {value:g} は 0 より大きい数ではないため、"
        f"既定値 {tunables[name]:g} で評価します"
        for name, value in unusable.items()
    )


def validate_rule_overrides(overrides: Mapping[str, Mapping[str, float]]) -> List[str]:
    """Return a message for every problem in ``config.rules.overrides``.

    Unknown rule IDs and non-tunable / ill-typed attributes are reported, so a
    typo in ``config.py`` fails at start-up instead of silently keeping the
    default threshold.  The rule registry must already be populated.
    """
    problems = rule_id_problems("rules.overrides", overrides)
    for rule_id, values in overrides.items():
        cls = _REGISTRY.get(rule_id)
        if cls is None:
            continue
        try:
            resolve_overrides(cls, values)
        except ValueError as exc:
            problems.append(f"rules.overrides: {exc}")
    return problems


def rule_id_problems(setting: str, rule_ids: Iterable[str]) -> List[str]:
    """Return a message for every ID in *rule_ids* that no rule is registered as.

    *setting* names where the IDs came from (``rules.disabled``, ``--only``);
    the message suggests the closest registered ID, e.g. for a lower-case one.
    The rule registry must already be populated.
    """
    problems: List[str] = []
    for rule_id in rule_ids:
        if rule_id in _REGISTRY:
            continue
        close = difflib.get_close_matches(
            rule_id.upper(), list(_REGISTRY), n=1, cutoff=0.8
        )
        if re.search(r"[;,、\s/|:]", rule_id):
            hint = (
                "ルール ID を複数書くときは , (カンマ) で区切ってください "
                "(config の disabled はリストの要素ごと)"
            )
        elif close:
            hint = f"{close[0]} のことですか?"
        else:
            hint = "ルール ID の一覧は procdiag explain で表示できます"
        problems.append(f"{setting}: 不明なルール ID です: {rule_id} ({hint})")
    return problems


# --- registry -----------------------------------------------------------------

_REGISTRY: Dict[str, Type[Rule]] = {}


def register(cls: Type[Rule]) -> Type[Rule]:
    """Class decorator: add a rule to the global registry by its ``rule_id``.

    Raises :class:`ValueError` when another rule class already has that ID, so
    an extra rule cannot silently take a built-in rule's place.  The same
    class registered again (its module imported again) replaces itself.
    """
    if not cls.rule_id:
        raise ValueError(f"ルールクラス {cls.__name__} に rule_id が設定されていません")
    existing = _REGISTRY.get(cls.rule_id)
    if existing is not None and _class_name(existing) != _class_name(cls):
        raise ValueError(
            f"ルール ID {cls.rule_id} は {_class_name(existing)} が使っているため、"
            f"{_class_name(cls)} を登録できません。別のルール ID にしてください"
        )
    _REGISTRY[cls.rule_id] = cls
    return cls


def _class_name(cls: type) -> str:
    return f"{cls.__module__}.{cls.__qualname__}"


def get_rule(rule_id: str) -> Optional[Type[Rule]]:
    """Look up a rule class by ID, or return None."""
    return _REGISTRY.get(rule_id)


def all_rules() -> Dict[str, Type[Rule]]:
    """Return a shallow copy of the full registry."""
    return dict(_REGISTRY)


def registry_names() -> List[str]:
    """Return sorted list of registered rule IDs."""
    return sorted(_REGISTRY)
