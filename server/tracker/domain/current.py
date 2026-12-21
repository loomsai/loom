"""How a tracker read counts a snapshot table: each key once, from its latest row.

A snapshot table holds a row per key per snapshot run (an instance, a component, a
release), so a statement over every row counts a key once per run and keeps keys that
are gone. Every statement over one reads its current rows instead (`current_sql`): per
key, the row with the latest snapshot time within a window measured from now, so a
stalled snapshot pipeline answers empty, never with stale rows presented as current. On
the instance table a key whose latest row is retired, or names an environment the rule
does not keep (in any case), is left out; an unset environment ('' or NULL) counts as any.

The rules are declared here, one per table, as part of the record contract. A source
supplies the columns they name through its views, its `columns` renames or its mapping;
a rule whose deciding column the source lacks, or reads as a default, makes the
templates over its table answer `not_provided` (`rule_needs`). One version rule
(`version_match_sql`) serves every read that matches a release.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from pydantic import Field

from server.core.input_bounds import ClosedModel
from server.tracker.domain.columns import INSTANCES

_IDENT = r"^[A-Za-z_][A-Za-z0-9_]{0,63}$"


class TierFilter(ClosedModel):
    """The environments a rule keeps: `column` among `keep` in any case, '' or NULL."""

    column: str = Field(..., pattern=_IDENT)
    keep: tuple[str, ...] = Field(..., min_length=1, max_length=16)


class CurrentRule(ClosedModel):
    """A snapshot table's current rows: per `key`, the row with the latest
    `snapshot_time` in the last `window_days`, unless that row is `retired` or outside
    the `tier`."""

    key: str = Field(..., pattern=_IDENT)
    snapshot_time: str = Field(..., pattern=_IDENT)
    retired: str | None = Field(default=None, pattern=_IDENT)
    tier: TierFilter | None = None
    window_days: int = Field(..., ge=1, le=365)


CURRENT: Final[dict[str, CurrentRule]] = {
    INSTANCES: CurrentRule(
        key="instance_id",
        snapshot_time="snapshotted_at",
        retired="is_retired",
        tier=TierFilter(column="environment", keep=("production",)),
        window_days=7,
    ),
    "component_risk_snapshot": CurrentRule(
        key="component", snapshot_time="computed_at", window_days=7
    ),
    # a release's health is asked about long after its last snapshot
    "release_health_snapshot": CurrentRule(
        key="release_version", snapshot_time="computed_at", window_days=365
    ),
}

# The `state` values of an instance that no longer runs. A stopped instance resumes on
# the same version, so it still counts.
RETIRED_STATES: Final = ("deleted", "terminated", "retired")


def retired_from_state(state: str) -> str:
    """`is_retired` from the expression `state` of an instance's state."""
    values = ", ".join(f"'{s}'" for s in RETIRED_STATES)
    return f"toUInt8(lower(toString({state})) IN ({values}))"


def rule_needs(table: str) -> tuple[str, ...]:
    """The inputs `table`'s rule decides on: the table, its snapshot time and its retired
    column. Without one of them, or with a default for it, the source cannot say which
    rows are current, so a template over the table answers `not_provided`. The tier
    column is not one: without it every environment counts, and the read says so."""
    rule = CURRENT[table]
    retired = (f"{table}.{rule.retired}",) if rule.retired else ()
    return (table, f"{table}.{rule.snapshot_time}", *retired)


def current_sql(
    table: str,
    db: str,
    cols: Sequence[str],
    *,
    key_filter: str = "",
    tier_applies: bool,
) -> str:
    """A parenthesised subquery of `table`'s current rows in `db`: the key, `snapshot_at`
    and each of `cols`, every column from the key's latest row in the window. The
    retired and tier filters apply to that latest row, so a key whose latest row is
    retired is left out even when an older one was not. `key_filter`, a predicate on the
    key column alone (such as `current_keys_sql`), narrows the keys before the latest row
    is picked; a predicate on any other column would pick an older row as the latest, so
    it applies outside, on the current rows. The tier filter applies only when
    `tier_applies` (the source holds the column), and compares the environment in any
    case. Binds `cur_window` and `cur_keep` (`current_params`).

    One `argMax` over a tuple takes every column from the same row, and the aggregates
    are named `_k`, `_t` and `_r`, so none shadows a stored column a filter reads."""
    rule = CURRENT[table]
    shown = [c for c in dict.fromkeys(cols) if c != rule.key]
    carried = list(shown)
    kept: list[str] = []
    # a NULL compares as NULL, which drops the row: an unset retired flag or environment
    # reads as live and as any environment, as '' and 0 do
    if rule.retired:
        carried.append(rule.retired)
        kept.append(f"ifNull(tupleElement(_r, {len(carried)}), 0) = 0")
    if rule.tier is not None and tier_applies:
        carried.append(rule.tier.column)
        env = f"lower(ifNull(tupleElement(_r, {len(carried)}), ''))"
        kept.append(f"({env} = '' OR {env} IN {{cur_keep:Array(String)}})")
    select = [
        f"_k AS {rule.key}",
        "_t AS snapshot_at",
        *(f"tupleElement(_r, {i}) AS {c}" for i, c in enumerate(shown, 1)),
    ]
    inner = [f"{rule.key} AS _k", f"max({rule.snapshot_time}) AS _t"]
    if carried:
        inner.append(f"argMax(tuple({', '.join(carried)}), {rule.snapshot_time}) AS _r")
    where = _in_window(rule)
    if key_filter:
        where += f" AND {key_filter}"
    outer = f" WHERE {' AND '.join(kept)}" if kept else ""
    return (
        f"(SELECT {', '.join(select)} FROM (SELECT {', '.join(inner)} FROM {db}.{table}"
        f" WHERE {where} GROUP BY {rule.key}){outer})"
    )


def current_keys_sql(table: str, db: str, predicate: str) -> str:
    """A `key_filter` for `current_sql`: the keys of `table` with a row in the window where
    `predicate` holds. A key whose current row matches has such a row, that one, so a
    read that applies `predicate` again on the current rows keeps the same rows, and
    groups only these keys' rows instead of every key's."""
    rule = CURRENT[table]
    return (
        f"{rule.key} IN (SELECT {rule.key} FROM {db}.{table}"
        f" WHERE {_in_window(rule)} AND {predicate})"
    )


def _in_window(rule: CurrentRule) -> str:
    return f"{rule.snapshot_time} >= now64(3) - INTERVAL {{cur_window:UInt16}} DAY"


def current_params(table: str) -> dict[str, Any]:
    """The parameters `current_sql` binds for `table`."""
    rule = CURRENT[table]
    params: dict[str, Any] = {"cur_window": rule.window_days}
    if rule.tier is not None:
        params["cur_keep"] = [k.lower() for k in rule.tier.keep]
    return params


def rule_counted(table: str, *, tier_applies: bool) -> dict[str, Any]:
    """What a read over `table`'s current rows counted, for its answer: the key counted
    once, the window, and on the instance table that retired rows are left out and which
    environments count (any, named, when the source has no tier column)."""
    rule = CURRENT[table]
    out: dict[str, Any] = {"latest_per": rule.key, "window_days": rule.window_days}
    if rule.retired:
        out["retired"] = "left out"
    if rule.tier is not None:
        out["environments"] = (
            list(rule.tier.keep)
            if tier_applies
            else f"any (the source has no {rule.tier.column} column)"
        )
    return out


def counted_text(c: Mapping[str, Any]) -> str:
    """`rule_counted` in words: "latest per instance_id in 7 days, retired left out,
    environments production or unset"."""
    bits = [f"latest per {c['latest_per']} in {c['window_days']} days"]
    if "retired" in c:
        bits.append(f"retired {c['retired']}")
    envs = c.get("environments")
    if isinstance(envs, list):
        bits.append(f"environments {', '.join(envs)} or unset")
    elif envs:
        bits.append(f"environments {envs}")
    return ", ".join(bits)


def rule_text(table: str) -> str:
    """`table`'s rule in words, as `tracker.contract` states it."""
    rule = CURRENT[table]
    text = (
        f"Each {rule.key} counts once, from its row with the latest {rule.snapshot_time} "
        f"in the last {rule.window_days} days"
    )
    if rule.retired:
        text += f"; it is left out when that row's {rule.retired} is 1"
    if rule.tier is not None:
        keep = " or ".join(rule.tier.keep)
        text += (
            f", or when its {rule.tier.column} is set and is not {keep}"
            f" (a source without {rule.tier.column} counts every environment)"
        )
    return text + "."


@dataclass(frozen=True)
class CurrentRead:
    """`table`'s current rows as one source reads them: whether the source holds the tier
    column, and the columns every statement carries besides its own (the `audience`
    column a scope clause reads)."""

    table: str
    db: str
    tier_applies: bool
    carry: tuple[str, ...] = ()

    def sql(self, *cols: str, key_filter: str = "") -> str:
        """The current rows carrying `cols` (`current_sql`)."""
        return current_sql(
            self.table,
            self.db,
            (*cols, *self.carry),
            key_filter=key_filter,
            tier_applies=self.tier_applies,
        )

    def keys_where(self, predicate: str) -> str:
        """A key filter for `sql`: the keys with a row in the window where `predicate`
        holds (`current_keys_sql`)."""
        return current_keys_sql(self.table, self.db, predicate)

    @property
    def params(self) -> dict[str, Any]:
        return current_params(self.table)

    @property
    def counted(self) -> dict[str, Any]:
        """What a read over these rows counted (`rule_counted`)."""
        return rule_counted(self.table, tier_applies=self.tier_applies)


# --- one version rule ------------------------------------------------------------

VERSION_RULE: Final = (
    "A version matches itself and every version that extends it at a dot: "
    "3.4 matches 3.4 and 3.4.1.7, never 3.40."
)


def normalise_version(v: str) -> str:
    """A version as a caller wrote it, without surrounding space or a trailing dot:
    "3.4." is "3.4"."""
    return str(v or "").strip().rstrip(".")


def version_match_sql(column: str) -> str:
    """`column` matches the version bound as `v` (`VERSION_RULE`): it equals it, or
    extends it at a dot."""
    return f"({column} = {{v:String}} OR startsWith({column}, concat({{v:String}}, '.')))"


__all__ = [
    "CURRENT",
    "RETIRED_STATES",
    "VERSION_RULE",
    "CurrentRead",
    "CurrentRule",
    "TierFilter",
    "counted_text",
    "current_keys_sql",
    "current_params",
    "current_sql",
    "normalise_version",
    "retired_from_state",
    "rule_counted",
    "rule_needs",
    "rule_text",
    "version_match_sql",
]
