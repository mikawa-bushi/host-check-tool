"""Diagnosis package: rules, engine, and statistical helpers for procdiag.

Re-exports the public API of ``engine`` and ``trend`` so callers can write::

    from procdiag.diagnosis import Engine, TrendFit, fit_linear

Eagerly imports the rule modules so that every ``@register`` decorator fires
and all built-in rules are registered in ``procdiag.core.all_rules()`` as
soon as this package is imported.  A new rule added to one of these modules is
picked up automatically; a new rule *module* must be added to the import list
below.
"""

from __future__ import annotations

# -- eager rule registration -------------------------------------------------
# Import order does not matter (rules are independent).
from . import (  # noqa: F401  (imported for @register side-effects)
    cpu,
    crash,
    io_disk,
    leak,
    memory,
    thermal,
)

# -- public re-exports -------------------------------------------------------
from .engine import Engine, fold
from .trend import (
    Period,
    TrendFit,
    detect_periodicity,
    detect_recurrence,
    extrapolate_full,
    fit_linear,
)

__all__ = [
    # engine
    "Engine",
    "fold",
    # trend
    "TrendFit",
    "Period",
    "fit_linear",
    "extrapolate_full",
    "detect_periodicity",
    "detect_recurrence",
]
