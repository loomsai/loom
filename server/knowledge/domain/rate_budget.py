"""A namespace administrator's declared upstream rate for a source: `declared_rps`, the
rate of every method class of the kind's client that `classes` does not name, an optional
`burst`, and `classes`, a rate per named method class. Pure: no I/O.

A request holds its budget back 1/rate seconds, and a burst sent back to back burst/rate
seconds, so requests sent at a lowered rate delay a raised or cleared one that long. Both
are bounded by `HOLD_MAX_S`: the lowest rate is its inverse, and a burst is at most
`burst_max`, that many seconds of requests at the lowest rate the burst shapes.

The value is stored as a plain object holding only the keys set (`stored`), {} for none:
in a native source's options, and in the sync detail of a source assigned to a worker,
whose registration bytes belong to the worker format. A stored value that does not read
back (`parsed`) is none: no draw runs at a rate nobody declared.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from typing import Any, Final

RPS_MAX: Final = 10_000.0  # not a setting: the wire's bound on a declared rate or burst
# not a setting: the longest the requests of a declared rate hold its budget back, the
# most they delay a raised or cleared rate.
HOLD_MAX_S: Final = 100.0
RPS_MIN: Final = 1 / HOLD_MAX_S  # the lowest declared rate: one request holds HOLD_MAX_S
CLASSES_MAX: Final = 16  # not a setting: the wire's bound on the named method classes
METHOD_CLASS_RE: Final = re.compile(r"[A-Za-z][A-Za-z0-9_.]{0,63}")
# The key a source assigned to a worker keeps its declared rate under, in its sync detail.
DETAIL_KEY: Final = "rate_budget"


def _rps(value: object) -> float | None:
    """A rate from RPS_MIN to RPS_MAX, else None; a bool is no number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    rate = float(value)
    return rate if math.isfinite(rate) and RPS_MIN <= rate <= RPS_MAX else None


def burst_max(budget: Mapping[str, Any]) -> float:
    """The largest burst `budget` takes: HOLD_MAX_S seconds of requests at the lowest rate
    it shapes, `declared_rps` or a class's; 0 with neither, as a burst alone binds no
    request. Rounded to a millionth, so a burst of 29 at 0.29 a second is taken as it
    reads."""
    rates = [*(budget.get("classes") or {}).values()]
    if budget.get("declared_rps") is not None:
        rates.append(budget["declared_rps"])
    return round(HOLD_MAX_S * min(rates), 6) if rates else 0.0


def millionths(n: float) -> str:
    """`n` to the millionth `burst_max` rounds to, with no trailing zero: a cap of
    123.4567 reads 123.4567, where `{:g}` would read 123.457, a burst past it."""
    return f"{n:.6f}".rstrip("0").rstrip(".")


def stored(budget: Mapping[str, Any]) -> dict[str, Any]:
    """`budget` as it is stored: the keys set, `classes` sorted; {} when none is set."""
    out: dict[str, Any] = {}
    if budget.get("declared_rps") is not None:
        out["declared_rps"] = float(budget["declared_rps"])
    if budget.get("burst") is not None:
        out["burst"] = float(budget["burst"])
    if classes := budget.get("classes"):
        out["classes"] = {str(c): float(rps) for c, rps in sorted(classes.items())}
    return out


def parsed(raw: object) -> dict[str, Any] | None:
    """A stored value read back: the stored form, {} for no value, None for one that does
    not read as a declared rate."""
    if raw is None:
        return {}
    if not isinstance(raw, Mapping) or set(raw) - {"declared_rps", "burst", "classes"}:
        return None
    declared, burst, classes = raw.get("declared_rps"), raw.get("burst"), raw.get("classes")
    if declared is not None and _rps(declared) is None:
        return None
    if classes is not None:
        if not isinstance(classes, Mapping) or len(classes) > CLASSES_MAX:
            return None
        for name, rps in classes.items():
            if not (isinstance(name, str) and METHOD_CLASS_RE.fullmatch(name)) or _rps(rps) is None:
                return None
    if burst is not None and (_rps(burst) is None or not 1 <= burst <= burst_max(raw)):
        return None
    return stored(raw)
