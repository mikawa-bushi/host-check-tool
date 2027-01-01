"""Configuration models for procdiag.

All configuration lives in a single ``config.py`` file (``ProcdiagConfig``).
Every model checks its fields when it is built; an invalid value raises
:class:`ConfigError` with a Japanese message to match the operator-friendly
convention of the rest of the tool.

The ``load_config`` function reads a user-supplied ``config.py`` by executing
it in a fresh namespace and extracting the ``config`` variable — the same
approach as netdiag's scenario files.  If the file is absent, a
``ProcdiagConfig()`` with all defaults is returned.  Without an explicit path
the file is ``./config.py``, which is only executed when no other user could
have written it (see :func:`config_trust_problem`).
"""

from __future__ import annotations

import copy
import dataclasses
import functools
import json
import math
import numbers
import os
import re
import reprlib
import typing
from collections.abc import Callable, Iterable, Mapping
from decimal import Decimal
from pathlib import Path
from typing import Any, Optional, TypeVar, Union

from .core.util import parse_duration

# ---------------------------------------------------------------------------
# Default path for the configuration file
# ---------------------------------------------------------------------------

DEFAULT_CONFIG_PATH = Path("./config.py")

# ---------------------------------------------------------------------------
# Field checking
# ---------------------------------------------------------------------------


class ConfigError(ValueError):
    """Every problem found in one config model, as ``(field, message)`` pairs."""

    def __init__(self, problems: list[tuple[str, str]], model: str = "") -> None:
        self.problems = problems
        super().__init__(
            "\n".join(f"{model} の {where}: {what}" for where, what in problems)
        )


def _within(key: str, error: ValueError) -> list[tuple[str, str]]:
    """*error*'s problems, placed under *key* (a field name or ``[index]``)."""
    if not isinstance(error, ConfigError):
        return [(key, str(error))]
    return [
        (f"{key}{where}" if where.startswith("[") else f"{key}.{where}", what)
        for where, what in error.problems
    ]


def _text(value: str | bytes) -> str:
    return value.decode() if isinstance(value, bytes) else value


# Numbers and flags may also be written as text ("2.5", "yes"), read by the
# rules procdiag 0.6 (pydantic) used: Unicode White_Space around it (not str.strip's
# \x1c-\x1f), ASCII digits, and single underscores between characters.
_SPACE = "\t\n\x0b\x0c\r \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006"
_SPACE += "\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
_FLOAT_TEXT = re.compile(
    r"[+-]?(inf|infinity|nan|(\d+\.?\d*|\.\d+)(e[+-]?\d+)?)", re.ASCII | re.IGNORECASE
)
_INT_TEXT = re.compile(r"[+-]?\d+(_\d+)*", re.ASCII)


def _float(value: Any) -> float:
    if isinstance(value, (str, bytes)):
        text = _text(value)
        for candidate in (text.strip(_SPACE), _without_underscores(text)):
            if _FLOAT_TEXT.fullmatch(candidate):
                return float(candidate)
        raise ValueError
    if isinstance(value, (numbers.Real, Decimal)):
        return float(value)
    raise TypeError


def _without_underscores(text: str) -> str:
    if text.startswith("_") or text.endswith("_") or "__" in text:
        return text
    return text.replace("_", "")


def _int(value: Any) -> int:
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, (str, bytes)):
        whole, dot, fraction = _text(value).strip(_SPACE).partition(".")
        if (
            dot
            and (not fraction or fraction.strip("0"))
            or not _INT_TEXT.fullmatch(whole)
        ):
            raise ValueError
        return int(whole)
    if isinstance(value, float) and not -(2**63) < value < 2**63:
        raise ValueError  # procdiag 0.6 took a float only in 64-bit range
    if isinstance(value, (numbers.Real, Decimal)):
        whole = int(value)
        if whole != value:
            raise ValueError
        return whole
    raise TypeError


_FLAG_WORDS = {
    **dict.fromkeys(("1", "on", "t", "true", "y", "yes"), True),
    **dict.fromkeys(("0", "off", "f", "false", "n", "no"), False),
}


def _bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (str, bytes)):
        return _FLAG_WORDS[_text(value).lower()]
    if isinstance(value, (numbers.Real, Decimal)) and value in (0, 1):
        return bool(value)
    raise TypeError


def _str(value: Any) -> str:
    if isinstance(value, str):
        return str.__str__(value)
    if isinstance(value, (bytes, bytearray)):
        return value.decode()
    raise TypeError


_SCALARS: dict[Any, tuple[Callable[[Any], Any], str]] = {
    float: (_float, "数"),
    int: (_int, "整数"),
    bool: (_bool, "True か False"),
    str: (_str, "文字列"),
}


def _convert(kind: Any, value: Any) -> Any:
    """*value* as the declared type *kind*, or :class:`ValueError` saying why not."""
    if typing.get_origin(kind) is Union:
        if value is None:
            return None
        (kind,) = (k for k in typing.get_args(kind) if k is not type(None))
        return _convert(kind, value)
    if typing.get_origin(kind) is list:
        try:
            if isinstance(value, (str, bytes, bytearray, Mapping)):
                raise TypeError
            items = iter(value)
        except TypeError:
            raise ValueError(
                f"リストでなければなりません: {reprlib.repr(value)}"
            ) from None
        (item,) = typing.get_args(kind)
        return _convert_each((f"[{i}]", item, x) for i, x in enumerate(items))
    if typing.get_origin(kind) is dict:
        if not isinstance(value, Mapping):
            raise ValueError(f"辞書でなければなりません: {reprlib.repr(value)}")
        key_kind, value_kind = typing.get_args(kind)
        keys = list(value)
        converted = _convert_each(
            [(f"[{k!r}]", key_kind, k) for k in keys]
            + [(f"[{k!r}]", value_kind, value[k]) for k in keys]
        )
        return dict(zip(converted[: len(keys)], converted[len(keys) :]))
    if isinstance(kind, type) and issubclass(kind, _Model):
        if isinstance(value, kind):
            return value
        if isinstance(value, Mapping) and all(isinstance(k, str) for k in value):
            return kind(**value)
        raise ValueError(
            f"{kind.__name__} か辞書でなければなりません: {reprlib.repr(value)}"
        )
    convert, what = _SCALARS[kind]
    try:
        return convert(value)
    except (ArithmeticError, LookupError, TypeError, ValueError):
        raise ValueError(f"{what}でなければなりません: {reprlib.repr(value)}") from None


def _convert_each(items: Iterable[tuple[str, Any, Any]]) -> list[Any]:
    """Each ``(key, kind, value)`` converted, or one error with every item's problems."""
    results, problems = [], []
    for key, kind, value in items:
        try:
            results.append(_convert(kind, value))
        except ValueError as e:
            problems += _within(key, e)
    if problems:
        raise ConfigError(problems)
    return results


Check = Callable[[Any], Any]


def _field(default: Any = dataclasses.MISSING, *checks: Check, **options: Any) -> Any:
    """A model field; a class as *default* makes a new one for each model.

    *checks* run in turn on a given value other than ``None`` and return it,
    maybe changed.  ``finite=False`` lets a float field hold NaN and inf (its
    checks then deal with them); every other float field refuses them.
    """
    if isinstance(default, type):
        return dataclasses.field(
            default_factory=default, metadata={"checks": checks, **options}
        )
    return dataclasses.field(default=default, metadata={"checks": checks, **options})


def _positive(message: str) -> Check:
    def check(value: Any) -> Any:
        if value <= 0:
            raise ValueError(f"{message}: {value}")
        return value

    return check


def _not_negative(message: str) -> Check:
    def check(value: Any) -> Any:
        if value < 0:
            raise ValueError(f"{message}: {value}")
        return value

    return check


def _no_such_field(name: str, fields: Iterable[str]) -> tuple[str, str]:
    return (name, f"そういう項目はありません。書ける項目: {', '.join(fields)}")


_M = TypeVar("_M", bound="_Model")


@functools.cache
def _hints(model: type) -> dict[str, Any]:
    return typing.get_type_hints(model)


class _Model:
    """Base of every config model: keyword fields only, each checked on the way in.

    NaN passes ``v <= 0`` and inf is "positive", so the per-field range checks
    alone would let ``system_interval=nan`` through, which makes the recorder
    spin: a float field refuses both unless it says ``finite=False``.
    """

    def __init__(self, /, **values: Any) -> None:
        fields = {f.name: f for f in dataclasses.fields(self)}
        problems = [
            _no_such_field(name, fields) for name in values if name not in fields
        ]
        for name, field in fields.items():
            if name not in values:
                if field.default is not dataclasses.MISSING:
                    object.__setattr__(self, name, field.default)
                elif field.default_factory is not dataclasses.MISSING:
                    object.__setattr__(self, name, field.default_factory())
                else:
                    problems.append((name, "必須の項目です"))
                continue
            try:
                object.__setattr__(self, name, self._checked(name, field, values[name]))
            except ValueError as e:
                problems += _within(name, e)
        if problems:
            raise ConfigError(problems, type(self).__name__)
        self.__post_init__()

    def _checked(self, name: str, field: dataclasses.Field, value: Any) -> Any:
        value = _convert(_hints(type(self))[name], value)
        for check in field.metadata["checks"] if value is not None else ():
            value = check(value)
        finite_only = field.metadata.get("finite", True)
        if finite_only and isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{name} は有限の数でなければなりません: {value}")
        return value

    def __setattr__(self, name: str, value: Any) -> None:
        """A field set after the model is built (``config.sampling.x = 2`` in a
        config file) takes the field's type, as the JSON in a recording did in
        procdiag 0.6 (a value of another kind is kept as given); the checks are not
        run until :func:`load_config` has the finished config.  A misspelt name is
        an error, not a new attribute that nothing reads."""
        if not name.startswith("_"):
            fields = [f.name for f in dataclasses.fields(self)]
            if name not in fields:
                raise ConfigError([_no_such_field(name, fields)], type(self).__name__)
            try:
                value = _convert(_hints(type(self))[name], value)
            except ValueError:
                pass  # kept as given, as 0.6 kept it
        object.__setattr__(self, name, value)

    def __post_init__(self) -> None:
        """Run once every field is set; a model that adjusts fields together does it here."""

    def copy_with(self: _M, **changes: Any) -> _M:
        """A shallow copy with *changes* set as given, not checked again."""
        twin = copy.copy(self)
        for name, value in changes.items():
            setattr(twin, name, value)
        return twin

    def to_json(self) -> str:
        """The fields as compact JSON text, as procdiag stores them in a DB's ``meta``.

        The text is byte for byte what procdiag 0.6 wrote for the same values:
        ``compare`` reports two recordings whose texts differ as recorded with
        different settings.  A path from the host that is not UTF-8 (a watch dir
        named in Shift_JIS) carries lone surrogates that UTF-8 cannot encode; the
        text then writes everything outside ASCII as ``\\uXXXX`` escapes, which
        read back as the same text, and inf as ``Infinity`` (0.6 did both).
        """
        data = _plain(self)
        text = _json(data)
        try:
            text.encode()
        except UnicodeEncodeError:
            text = json.dumps(data, separators=(",", ":"), default=_as_text)
        return text


def _as_text(value: Any) -> str:
    """A value a config file set after building the model, in no JSON type."""
    return value.decode(errors="replace") if isinstance(value, bytes) else str(value)


def _json(value: Any) -> str:
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(
                f"{_json(k if isinstance(k, str) else _as_text(k))}:{_json(v)}"
                for k, v in value.items()
            )
            + "}"
        )
    if isinstance(value, list):
        return "[" + ",".join(_json(v) for v in value) + "]"
    if isinstance(value, float):
        if not math.isfinite(value):
            return "null"
        # 0.00001 and 1e-6, where repr() gives 1e-05 and 1e-06.
        text = repr(value)
        digits, _, power = text.partition("e")
        if not power:
            return text
        if int(power) == -5:
            return "-" * (value < 0) + "0.0000" + digits.lstrip("-").replace(".", "")
        return f"{digits}e{int(power):+d}"
    return json.dumps(value, ensure_ascii=False, default=_as_text)


def _as_declared(kind: Any, value: Any) -> Any:
    """*value* converted like a field: a dict in it may have been edited in place."""
    try:
        return _convert(kind, value)
    except ValueError:
        return value


def _plain(value: Any) -> Any:
    """*value* as dicts, lists and plain values."""
    if isinstance(value, _Model):
        return {
            name: _plain(_as_declared(kind, getattr(value, name)))
            for name, kind in _hints(type(value)).items()
        }
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    if isinstance(value, dict):
        return {k: _plain(v) for k, v in value.items()}
    return value


# Fields, repr and == come from dataclasses; _Model.__init__ checks the values.
_model = dataclasses.dataclass(init=False)

# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------


@_model
class WatchDir(_Model):
    """One entry in the ``watch_dirs`` list."""

    path: str = _field(dataclasses.MISSING, os.path.expanduser)
    time_budget_sec: float = _field(
        10.0, _positive("time_budget_sec は正の数でなければなりません")
    )


_INTERVAL = _positive("サンプリング間隔は正の数でなければなりません")


@_model
class SamplingConfig(_Model):
    """Tier-interval and watch-dir settings."""

    system_interval: float = _field(1.0, _INTERVAL)  # T1 — seconds
    cgroup_interval: float = _field(5.0, _INTERVAL)  # T2a
    process_interval: float = _field(10.0, _INTERVAL)  # T2b
    disk_interval: float = _field(60.0, _INTERVAL)  # T3 disk_usage
    dir_scan_interval: float = _field(3600.0, _INTERVAL)  # T3 watch_dirs
    thermal_interval: float = _field(10.0, _INTERVAL)  # T3 温度 / cpufreq
    service_interval: float = _field(300.0, _INTERVAL)  # T3 systemd 自動再起動 / failed
    kernel_log_interval: float = _field(300.0, _INTERVAL)  # T3 カーネルログの異常
    watch_dirs: list[WatchDir] = _field(list)
    cmdline_normalize: bool = _field(True)
    # PSS pre-check interval (seconds). 0 disables the job.
    pss_precheck_interval: float = _field(
        3600.0, _not_negative("pss_precheck_interval は0以上でなければなりません")
    )


_PSI = _not_negative("PSI閾値は0以上でなければなりません")
_POSITIVE_INT = _positive("値は正の整数でなければなりません")


@_model
class TriggerConfig(_Model):
    """Spike-trigger thresholds and debounce settings."""

    psi_cpu_some10: float = _field(20.0, _PSI)
    psi_mem_some10: float = _field(5.0, _PSI)
    psi_mem_full10: float = _field(1.0, _PSI)
    psi_io_some10: float = _field(30.0, _PSI)
    spike_cooldown_sec: int = _field(30, _POSITIVE_INT)
    # fires / 5 minutes before storm mode
    spike_storm_threshold: int = _field(10, _POSITIVE_INT)


# 1.0001 would widen an interval by 0.01 % a minute: 12 days to double it.  procdiag
# 0.6 took any factor above 0 (inf and NaN too), so one that does not work is
# used as this, not refused: a refusal ends ``record`` with exit code 4, which
# the unit does not restart on.
_MIN_THROTTLE_FACTOR = 1.1


def _written(value: float) -> str:
    """*value* as the config file wrote it: 1.5 and 1 short, 1.0999999 in full."""
    short = f"{value:g}"
    return short if not math.isfinite(value) or float(short) == value else repr(value)


_POSITIVE = _positive("値は正の数でなければなりません")


@_model
class BudgetConfig(_Model):
    """Self-throttling overhead budget."""

    overhead_budget_pct: float = _field(1.0, _POSITIVE)
    throttle_factor: float = _field(
        1.5,
        _positive(
            "throttle_factor は 0 より大きい数でなければなりません "
            "(自動減速で Tier-2b の間隔を何倍にするか)"
        ),
        finite=False,
    )
    throttle_max_interval: float = _field(60.0, _POSITIVE)
    # Seconds after start excluded from the overhead average (start-up cost).
    warmup_sec: float = _field(
        60.0, _not_negative("warmup_sec は0以上でなければなりません")
    )

    # The factor the config file gave, when it was not used.
    _throttle_written = None

    def __post_init__(self) -> None:
        factor = self.throttle_factor
        if not math.isfinite(factor) or factor < _MIN_THROTTLE_FACTOR:
            self._throttle_written = factor
            self.throttle_factor = _MIN_THROTTLE_FACTOR

    def throttle_notice(self) -> Optional[str]:
        """Why ``throttle_factor`` is not what the config file says, or ``None``."""
        written = self._throttle_written
        if written is None or self.throttle_factor != _MIN_THROTTLE_FACTOR:
            return None
        minimum = f"{_MIN_THROTTLE_FACTOR:g}"
        if not math.isfinite(written):
            why = "有限の数ではないため自動減速に使えません"
        else:
            why = (
                f"{minimum} 未満では自動減速になりません (1 に近いと間隔がほとんど広がらず、"
                "1 以下では広がりません)"
            )
        return (
            f"budget.throttle_factor に {_written(written)} が書かれていますが、{why}。"
            f"{minimum} として使います。{minimum} 以上の値に書き直してください"
        )


def _duration(value: str) -> str:
    try:
        parse_duration(value)
    except ValueError as e:
        raise ValueError(f"保持期間の形式が不正です: {e}") from e
    return value


@_model
class RetentionConfig(_Model):
    """Data-retention policy."""

    raw: str = _field("48h", _duration)
    rollup: str = _field("90d", _duration)
    # DB size guard. None disables the size check.
    db_max_size_mb: Optional[float] = _field(
        2048.0, _positive("db_max_size_mb は正の数でなければなりません")
    )
    # Minimum free disk space before the guard triggers (MB).
    min_free_disk_mb: float = _field(
        512.0, _positive("min_free_disk_mb は正の数でなければなりません")
    )


def _no_nan_threshold(overrides: dict[str, dict[str, float]]) -> dict:
    # inf stays legal: an unbounded threshold (CPU-PERIODIC-01 tol_sec) is
    # meaningful, while NaN compares false both ways and silently disables
    # the rule.
    for rule_id, values in overrides.items():
        for name, number in values.items():
            if math.isnan(number):
                raise ValueError(
                    f"overrides の {rule_id} の {name} が NaN です。"
                    "しきい値には数を書いてください"
                )
    return overrides


@_model
class RulesConfig(_Model):
    """Rule-engine settings."""

    disabled: list[str] = _field(list)
    extra_rules: list[str] = _field(list)  # importlib paths
    # 0 = no minimum: instantaneous rules (and tests) may waive the guard.
    min_observation_hours: float = _field(
        6.0, _not_negative("min_observation_hours は0以上でなければなりません")
    )
    journal_size_warn_gb: float = _field(4.0, _POSITIVE)
    # Per-rule threshold overrides: {"CPU-SATURATION-01": {"psi_threshold": 30}}.
    # Keys are checked against each rule's tunables at start-up.
    overrides: dict[str, dict[str, float]] = _field(dict, _no_nan_threshold)


@_model
class ReportConfig(_Model):
    """Report-generation settings."""

    lang: str = _field("ja")
    hostname_label: Optional[str] = _field(None)  # display name for the report title


# ---------------------------------------------------------------------------
# Root model
# ---------------------------------------------------------------------------


def _expand_home(value: str) -> str:
    if not value.strip():
        raise ValueError("db_path が空です。DB ファイルのパスを指定してください")
    return os.path.expanduser(value)


@_model
class ProcdiagConfig(_Model):
    """Root configuration for procdiag.

    Instantiate with no arguments to use all defaults.  Pass keyword
    arguments or load from a ``config.py`` file with :func:`load_config`.
    """

    db_path: str = _field("./procdiag.db", _expand_home)
    sampling: SamplingConfig = _field(SamplingConfig)
    trigger: TriggerConfig = _field(TriggerConfig)
    budget: BudgetConfig = _field(BudgetConfig)
    retention: RetentionConfig = _field(RetentionConfig)
    rules: RulesConfig = _field(RulesConfig)
    report: ReportConfig = _field(ReportConfig)

    # (DB in use, config-relative path that had no DB), set by load_config.
    _db_fallback = None

    def with_db_path(self, db_path: str) -> "ProcdiagConfig":
        """A copy that records into *db_path*, ``~`` expanded.

        The path is the user's own choice, so it has no old-place notice to give.
        """
        return self.copy_with(db_path=os.path.expanduser(db_path), _db_fallback=None)

    def db_path_notice(self) -> Optional[str]:
        """Why ``db_path`` is not where the config file says, or ``None``.

        Only :func:`load_config` sets this up, when it used a DB at the place
        procdiag looked before; overriding ``db_path`` clears it.
        """
        if self._db_fallback is None or self._db_fallback[0] != self.db_path:
            return None
        used, unused = self._db_fallback
        return (
            f"設定の db_path は {unused} を指しますが、そこに DB が無いため、"
            f"以前の版の位置 (カレントフォルダから) にある {used} を使います。"
            f"db_path を絶対パス {used} に書き換えるか、DB を {unused} に移してください"
        )


# ---------------------------------------------------------------------------
# Config template
# ---------------------------------------------------------------------------

CONFIG_TEMPLATE: str = """\
# procdiag 設定ファイル
# 変更したい項目だけ上書きしてください。それ以外は既定値が使われます。

from procdiag.config import (
    ProcdiagConfig,
    SamplingConfig,
    WatchDir,
    TriggerConfig,
    BudgetConfig,
    RetentionConfig,
    RulesConfig,
    ReportConfig,
)

config = ProcdiagConfig(
    # 記録先DB。相対パスはこの config.py のあるフォルダからの位置 (~ はホームフォルダ)
    db_path="./data/procdiag.db",

    sampling=SamplingConfig(
        system_interval=1.0,          # Tier1: システム全体 + PSI (秒)
        cgroup_interval=5.0,          # Tier2a: cgroup統計 (秒)
        process_interval=10.0,        # Tier2b: プロセス走査 (秒)
        disk_interval=60.0,           # Tier3: ディスク使用量 (秒)
        dir_scan_interval=3600.0,     # Tier3: ディレクトリサイズ走査 (秒)
        thermal_interval=10.0,        # Tier3: CPU温度・クロック (秒)
        service_interval=300.0,       # Tier3: systemd サービスの自動再起動・failed (秒)
        kernel_log_interval=300.0,    # Tier3: カーネルログの異常 (秒)
        watch_dirs=[
            # WatchDir(path="/var/log", time_budget_sec=10),
            # WatchDir(path="/var/log/journal"),  # DISK-JOURNAL-01 用 (/var/log だけでは測れない)
            # WatchDir(path="~/myapp/data"),  # ~ はホームフォルダ。相対パスはこの config.py のフォルダから
        ],
        cmdline_normalize=True,       # 数字引数をプレースホルダに置換してプロセス台帳爆発を防ぐ
        pss_precheck_interval=3600.0, # PSS精査候補の事前チェック間隔 (秒)。0で無効
    ),

    trigger=TriggerConfig(
        psi_cpu_some10=20.0,       # CPU PSI閾値 (%)
        psi_mem_some10=5.0,        # メモリ PSI閾値 (%)
        psi_mem_full10=1.0,        # メモリ full PSI閾値 (%)
        psi_io_some10=30.0,        # I/O PSI閾値 (%)
        spike_cooldown_sec=30,     # スパイク再発火の最短間隔 (秒)
        spike_storm_threshold=10,  # ストーム判定: 回/5分
    ),

    budget=BudgetConfig(
        overhead_budget_pct=1.0,   # 自己CPUオーバーヘッド上限 (%)
        throttle_factor=1.5,       # 超過時のTier2b間隔拡大係数 (1.1 未満・inf・nan は 1.1 として使う)
        throttle_max_interval=60.0, # 自動減速で広げる Tier2b 間隔の上限 (秒)
        warmup_sec=60.0,           # 起動直後この秒数は自己負荷の判定から除外
    ),

    retention=RetentionConfig(
        raw="48h",             # 生サンプルの保持期間
        rollup="90d",          # 1分ロールアップの保持期間
        db_max_size_mb=2048.0, # DB最大サイズ (MB)。None で無効
        min_free_disk_mb=512.0, # 最低空きディスク容量 (MB)
    ),

    rules=RulesConfig(
        disabled=[],                # 無効化するルールID例: ["ZOMBIE-01"]
        extra_rules=[],             # ユーザー定義ルールのimportパス
        min_observation_hours=6.0,  # ルール発火に必要な最低観測時間
        journal_size_warn_gb=4.0,   # journald警告閾値 (GB)
        # ルールごとのしきい値上書き。調整可能な項目は procdiag explain <RULE-ID> で確認
        overrides={
            # "CPU-SATURATION-01": {"psi_threshold": 30.0},
            # "DISK-FULL-01": {"warning_days": 14},
        },
    ),

    report=ReportConfig(
        lang="ja",
        hostname_label=None,        # レポート表題用ラベル 例: "ライン制御PC"
    ),
)
"""

# ---------------------------------------------------------------------------
# Config loader
# ---------------------------------------------------------------------------


def config_trust_problem(path: Path) -> Optional[str]:
    """Why another user could change what *path* does, or ``None`` when none can.

    ``load_config`` executes the file, so whoever can rewrite it, or swap it
    for another file, runs code as the user running procdiag.  That is the
    file's owner unless it is the current user or root, anyone when the file
    is world-writable, and anyone when its folder is world-writable without
    the sticky bit (or with a sticky bit but another user's ownership).
    """
    me = os.geteuid()
    info = path.stat()
    if info.st_uid not in (me, 0):
        return (
            f"{path} は他のユーザー (uid {info.st_uid}) の所有です。"
            "自分の所有にするか (chown)、別の場所に置いてください"
        )
    if info.st_mode & 0o002:
        return (
            f"{path} が誰でも書き込み可能 (world-writable) です。"
            "chmod o-w で権限を絞ってください"
        )
    folders = {Path(os.path.abspath(path)).parent, path.resolve().parent}
    for folder in sorted(folders):
        info = folder.stat()
        sticky_and_trusted = info.st_mode & 0o1000 and info.st_uid in (me, 0)
        if info.st_mode & 0o002 and not sticky_and_trusted:
            return (
                f"{path} のあるフォルダ {folder} は誰でも書き込めるため、"
                "他のユーザーがファイルを差し替えられます "
                "(sticky ビットが無い、または所有者が自分・root 以外です)。"
                "chmod +t で sticky ビットを付けるか、別のフォルダに置いてください"
            )
    return None


def _checked_config(cfg: ProcdiagConfig) -> ProcdiagConfig:
    """*cfg* built anew from its values, so those set after it was built are checked.

    Raises :class:`ConfigError` like the constructors do.
    """
    values = _plain(cfg)
    if isinstance(cfg.db_path, os.PathLike):  # worked when set after building
        values["db_path"] = os.fspath(cfg.db_path)
    budget = cfg.budget
    if isinstance(budget, BudgetConfig) and budget.throttle_notice():
        values["budget"]["throttle_factor"] = budget._throttle_written
    return type(cfg)(**values)


def load_config(path: Optional[Path] = None) -> ProcdiagConfig:
    """Load a ``ProcdiagConfig`` from *path*.

    Resolution order:

    1. If *path* is given explicitly, read that file.
    2. If *path* is ``None`` and ``./config.py`` exists, read it, unless
       :func:`config_trust_problem` says another user could have written it.
    3. Otherwise return a ``ProcdiagConfig()`` with all defaults.

    The file is executed in a fresh namespace; the ``config`` variable in
    that namespace is returned, every value checked again: the file may have set
    some after building the models.  This is the same ``exec``-based loading used
    by netdiag for scenario files — it lets operators use full Python
    expressions in the config without a custom parser.

    A relative ``db_path`` or watch dir read from a file is relative to that
    file's folder, so one config names one DB wherever procdiag runs; with no
    file it stays relative to the current folder.  When there is no DB there
    but there is one at the same relative path from the current folder, where
    procdiag looked before, that one is used so an existing unit keeps its
    history, and :meth:`ProcdiagConfig.db_path_notice` says so.

    Raises :class:`ValueError` with a Japanese message on any loading error.
    """
    # os.path.exists, not Path.exists: before Python 3.12 the latter raises
    # PermissionError for a path below a folder that cannot be entered.
    implicit = path is None
    if path is None:
        candidate = DEFAULT_CONFIG_PATH
        if not os.path.exists(candidate):
            return ProcdiagConfig()
        path = candidate

    if not os.path.exists(path):
        raise ValueError(f"設定ファイルが見つかりません: {path}")

    if implicit:
        try:
            problem = config_trust_problem(Path(path))
        except OSError as e:
            raise ValueError(
                f"設定ファイルの所有者を確認できません: {path} ({e})"
            ) from e
        if problem:
            raise ValueError(
                f"カレントフォルダの {path} は実行しません。{problem}\n"
                f"このファイルを使うときは --config {path} と指定してください"
            )

    hint = (
        "\n(--config を省いたので、カレントフォルダの config.py を読みました。"
        "別のファイルは --config で指定してください)"
        if implicit
        else ""
    )
    namespace: dict[str, Any] = {}
    try:
        # Bytes: Python then honours a BOM or a "coding:" line, as for any .py.
        source = Path(path).read_bytes()
        exec(compile(source, str(path), "exec"), namespace)  # noqa: S102
    except SystemExit as e:
        # Not an Exception: left alone it would end procdiag with the file's code.
        said = f"\n{e.code}" if isinstance(e.code, str) else f" (終了コード {e.code})"
        raise ValueError(
            f"設定ファイルが sys.exit() でプログラムを終わらせようとしました: {path}"
            f"{said}{hint}"
        ) from e
    except Exception as e:
        raise ValueError(
            f"設定ファイルの読み込みに失敗しました: {path}\n{e}{hint}"
        ) from e

    if "config" not in namespace:
        raise ValueError(
            f"設定ファイルに 'config' 変数が定義されていません: {path}{hint}"
        )

    cfg = namespace["config"]
    if not isinstance(cfg, ProcdiagConfig):
        raise ValueError(
            "'config' 変数が ProcdiagConfig のインスタンスではありません: "
            f"{type(cfg)}{hint}"
        )
    try:
        cfg = _checked_config(cfg)
    except ConfigError as e:
        raise ValueError(
            f"設定ファイルの読み込みに失敗しました: {path}\n{e}{hint}"
        ) from e
    folder = Path(os.path.abspath(path)).parent
    for watched in cfg.sampling.watch_dirs:
        if watched.path and not os.path.isabs(watched.path):
            watched.path = str(folder / watched.path)
    if not Path(cfg.db_path).is_absolute():
        db = folder / cfg.db_path
        old = Path(os.path.abspath(cfg.db_path))
        if not os.path.exists(db) and os.path.isfile(old):
            cfg = cfg.copy_with(db_path=str(old))
            cfg._db_fallback = (str(old), str(db))
        else:
            cfg = cfg.copy_with(db_path=str(db))
    return cfg
