"""How far each tier's watermark trails the tip the ingest pass last fetched.

The ingest pass counts, after each fetch and again at the end of its work on the entry,
every watermark's first-parent distance to the tip it fetched and keeps the counts in
one `tier_lags` state row per entry (`server.code.app.index.tier_lags`). A lag is known
while that row's tip is the entry's `clone_head`, the `clone_head` row (rewritten on
every fetch) is recent, and the watermark is still the one counted from; a watermark
that moved since (a compiler tier between ingest passes) is advancing, so it reads 0
until the next pass counts it again. Pure: the ingest pass writes the row, and the
`code_tier_failing` problem and the fleet tier gauges read it.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime

from server.code.domain.index.state import IndexState
from server.code.domain.index.tier_health import (
    COMPILER_TIERS,
    STATE_PREFIX,
    WATERMARK_FOR_TIER,
    owner,
)
from server.core.datetimes import to_naive_utc

KEY = "tier_lags"
CLONE_HEAD_KEY = "clone_head"
# The tiers a lag is counted for, each once: ingest and every compiler tier (clang_full
# shares clang's watermark; fetch has none).
LAG_TIERS: tuple[str, ...] = ("ingest", *COMPILER_TIERS)
WATERMARK_KEYS: tuple[str, ...] = tuple(WATERMARK_FOR_TIER[t] for t in LAG_TIERS)


@dataclass(frozen=True)
class TierLags:
    """The tip the pass fetched and, per watermark key, the mark it counted from and
    the commits it trails that tip by (-1: the count failed)."""

    tip: str
    lags: dict[str, tuple[str, int]] = field(default_factory=dict)

    def to_json(self) -> str:
        lags = {k: [mark, n] for k, (mark, n) in sorted(self.lags.items())}
        return json.dumps({"tip": self.tip, "lags": lags}, sort_keys=True)


def parse(raw: str) -> TierLags | None:
    """The row stored as `raw`, or None when there is none or it does not parse."""
    if not raw:
        return None
    try:
        data = json.loads(raw)
        lags = {str(k): (str(v[0]), int(v[1])) for k, v in dict(data.get("lags") or {}).items()}
        return TierLags(tip=str(data.get("tip") or ""), lags=lags)
    except (ValueError, TypeError, AttributeError, IndexError):
        return None


def _value(state: IndexState, key: str) -> str:
    return str((state.get(key) or {}).get("value") or "")


def known_lag(state: IndexState, key: str, now: datetime, max_age_s: float) -> int:
    """Commits the watermark `key` trails the fetched tip by, or -1 when unknown: no
    watermark, no count against the current `clone_head`, a `clone_head` older than
    `max_age_s` (no pass fetched the entry since), or a failed count. 0 for a watermark
    that moved after the count."""
    mark = _value(state, key)
    tip = _value(state, CLONE_HEAD_KEY)
    fetched_at = (state.get(CLONE_HEAD_KEY) or {}).get("updated_at")
    if not mark or not tip or not isinstance(fetched_at, datetime):
        return -1
    if (to_naive_utc(now) - to_naive_utc(fetched_at)).total_seconds() > max_age_s:
        return -1
    counted = parse(_value(state, KEY))
    if counted is None or counted.tip != tip or key not in counted.lags:
        return -1
    counted_mark, commits = counted.lags[key]
    return commits if counted_mark == mark else 0


def tenant_failing(state: IndexState, tier: str) -> bool:
    """Whether the entry's record of `tier` is failing with a kind the tenant owns (its
    own build, pins or submodules): such an entry neither counts as behind nor as
    unmeasured, since its watermark cannot move until the tenant fixes it."""
    raw = _value(state, f"{STATE_PREFIX}{tier}")
    try:
        record = json.loads(raw) if raw else {}
    except ValueError:
        return False
    if not isinstance(record, dict) or record.get("state") != "failing":
        return False
    return owner(str(record.get("kind") or "")) == "tenant"


def runs_tier(state: IndexState, tier: str) -> bool:
    """Whether a configured local entry runs `tier`: ingest runs on every one, a compiler
    tier on the entries holding its record (`tier_health.owned`)."""
    return tier == "ingest" or bool(_value(state, f"{STATE_PREFIX}{tier}"))


def lag_counts(
    states: dict[tuple[str, str], IndexState],
    *,
    tiers: Collection[str],
    now: datetime,
    max_age_s: float,
    stale_after: int,
) -> dict[str, dict[str, int]]:
    """Per tier of `tiers` the deployment runs: the entries behind (known lag above
    `stale_after`), measured (lag known) and unmeasured (lag unknown), and the distinct
    orgs behind and unmeasured, each over the entries running the tier with no
    tenant-owned failing record on it. `states` holds the configured local entries'
    state rows."""
    out: dict[str, dict[str, int]] = {}
    behind_orgs: dict[str, set[str]] = {}
    unmeasured_orgs: dict[str, set[str]] = {}
    for (org, _ns), state in states.items():
        for tier in LAG_TIERS:
            if tier not in tiers or not runs_tier(state, tier):
                continue
            counts = out.setdefault(tier, {"behind": 0, "measured": 0, "unmeasured": 0})
            if tenant_failing(state, tier):
                continue
            lag = known_lag(state, WATERMARK_FOR_TIER[tier], now, max_age_s)
            if lag < 0:
                counts["unmeasured"] += 1
                unmeasured_orgs.setdefault(tier, set()).add(org)
                continue
            counts["measured"] += 1
            if lag > stale_after:
                counts["behind"] += 1
                behind_orgs.setdefault(tier, set()).add(org)
    for tier, counts in out.items():
        counts["behind_orgs"] = len(behind_orgs.get(tier, ()))
        counts["unmeasured_orgs"] = len(unmeasured_orgs.get(tier, ()))
    return out
