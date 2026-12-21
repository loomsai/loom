"""Which upstream rows a tracker namespace reads: one predicate per table, built
over bound `Array(String)` parameters, so no repository, container or audience
value is ever part of a statement's text.

- Item tables (`github_issues`, `github_prs`) are read only inside the namespace's
  `repos`. A standard namespace reads their public rows; a restricted one also
  reads the private rows of the containers its audience declares.
- The restricted-only tables are read only by a restricted namespace, and only the
  rows its audience reaches: a row whose container (the part of `source_id` before
  `#`) the audience declares, or, where the table has an `audience` column, a row
  whose value the audience declares. A table whose rows carry no `source_id` is
  read whole when its configured container (`tracker_restricted_repos_json`) is
  declared.
- A table the audience does not reach is refused (`admits=False`) and named as
  `audience:<table>`: answering it as empty would claim nothing exists.

`edges` and `rel_instance_mentions` are read only by ids of rows already admitted,
and the snapshot tables hold no item rows, so neither takes a clause.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Final

from pydantic import Field, field_validator, model_validator

from server.core.input_bounds import ClosedModel
from server.settings import settings
from server.tracker.domain.columns import INSTANCES
from server.tracker.domain.contract import SETTING_INPUT

if TYPE_CHECKING:
    from server.tracker.domain.namespaces import TrackerNamespace

# Entries per list of an audience: one bound parameter of each predicate.
AUDIENCE_MAX: Final = 300  # not a setting: the wire contract's bound
# A container is the part of `source_id` before '#'; a value is any one-line text.
_CONTAINER_RE = re.compile(r"[^#\s\x00-\x1f]{1,200}")
_VALUE_RE = re.compile(r"[^\x00-\x1f]{1,200}")

ITEM_TABLES: Final = frozenset({"github_issues", "github_prs"})
# Restricted-only tables whose rows carry a `source_id`.
CONTAINER_TABLES: Final = frozenset({"core_incidents", "support_cases", "slack_threads"})
# Restricted-only tables whose rows carry no `source_id`: the kind of
# `tracker_restricted_repos_json` whose container admits the whole table, or None when
# only the `audience` column can admit a row.
CONTAINERLESS: Final[dict[str, str | None]] = {"slack_incidents": "incident", INSTANCES: None}
RESTRICTED_ONLY: Final = CONTAINER_TABLES | frozenset(CONTAINERLESS)


def _entries(raw: list[str], pattern: re.Pattern[str], what: str) -> list[str]:
    """`raw` stripped, the empty entries dropped, each once, sorted. An entry that does
    not match is refused by its position: an entry is any text, so the refusal holds no
    part of it."""
    kept: set[str] = set()
    for i, entry in enumerate(raw):
        value = entry.strip()
        if not value:
            continue
        if not pattern.fullmatch(value):
            raise ValueError(f"entry {i} is not {what}")
        kept.add(value)
    return sorted(kept)


class Audience(ClosedModel):
    """Which restricted rows a restricted tracker namespace's readers may see."""

    containers: list[str] = Field(
        default_factory=list,
        max_length=AUDIENCE_MAX,
        description="Containers (the part of source_id before '#') whose private and "
        "restricted rows the namespace reads.",
    )
    values: list[str] = Field(
        default_factory=list,
        max_length=AUDIENCE_MAX,
        description="Values of the restricted tables' audience column the namespace reads.",
    )

    @field_validator("containers")
    @classmethod
    def _containers(cls, raw: list[str]) -> list[str]:
        return _entries(
            raw, _CONTAINER_RE, "a container: no '#', space or control character, 1 to 200 long"
        )

    @field_validator("values")
    @classmethod
    def _values(cls, raw: list[str]) -> list[str]:
        return _entries(raw, _VALUE_RE, "a value: no control character, 1 to 200 long")

    @model_validator(mode="after")
    def _names_something(self) -> Audience:
        if not self.containers and not self.values:
            raise ValueError("an audience names at least one container or value")
        return self


@dataclass(frozen=True)
class ScopeClause:
    """One table's predicate for one namespace. `sql` binds only names of `params`;
    it is "" when the table is refused, and `lacking` then names it."""

    sql: str
    params: dict[str, list[str]] = field(default_factory=dict)
    admits: bool = True
    lacking: tuple[str, ...] = ()


def _refused(table: str) -> ScopeClause:
    return ScopeClause("", admits=False, lacking=(f"audience:{table}",))


def restricted_repo(kind: str) -> str:
    """The `Org/repo` whose numbers name `kind` records ("escalation", "incident"),
    from `tracker_restricted_repos_json`; '' when none is configured."""
    raw = settings.tracker_restricted_repos_json.strip()
    try:
        repos = json.loads(raw) if raw else {}
    except ValueError:
        return ""
    return str(repos.get(kind) or "").strip() if isinstance(repos, dict) else ""


def settings_held() -> frozenset[str]:
    """The template inputs Loom's own setting holds: each kind whose restricted
    repository `tracker_restricted_repos_json` names, as `SETTING_INPUT + kind`."""
    return frozenset(
        SETTING_INPUT + kind for kind in ("incident", "escalation") if restricted_repo(kind)
    )


def _container(alias: str) -> str:
    # the whole expression in every predicate: an alias of it would shadow `source_id`
    return f"splitByChar('#', {alias}source_id)[1]"


@dataclass(frozen=True)
class Reach:
    """What admits a restricted-only table's rows under an audience: its declared
    containers (by `source_id`), its declared values (by the `audience` column), or the
    configured container, which admits a table without `source_id` whole."""

    containers: bool = False
    values: bool = False
    whole: bool = False

    @property
    def covered(self) -> bool:
        return self.containers or self.values or self.whole


def reach(
    table: str, containers: Sequence[str], values: Sequence[str], *, audience_column: bool
) -> Reach:
    """What admits `table`'s rows under an audience of `containers` and `values`.
    `audience_column` says the source holds a real `audience` column on the table:
    without one, values admit nothing."""
    by_values = audience_column and bool(values)
    if table in CONTAINER_TABLES:
        return Reach(containers=bool(containers), values=by_values)
    kind = CONTAINERLESS.get(table)
    if kind is not None and (repo := restricted_repo(kind)) and repo in containers:
        return Reach(whole=True)
    return Reach(values=by_values)


def scope_sql(
    ns: TrackerNamespace, table: str, *, alias: str = "", audience_column: bool = False
) -> ScopeClause:
    """`table`'s predicate for `ns`; `alias` qualifies its columns, and `audience_column`
    says the source holds a real `audience` column on the table."""
    a = f"{alias}." if alias else ""
    c = _container(a)
    repos = {"scope_repos": list(ns.repos)}
    if table in ITEM_TABLES:
        if not ns.restricted:
            return ScopeClause(f"{a}is_private = 0 AND {c} IN {{scope_repos:Array(String)}}", repos)
        return ScopeClause(
            f"{c} IN {{scope_repos:Array(String)}}"
            f" AND ({a}is_private = 0 OR {c} IN {{scope_containers:Array(String)}})",
            {**repos, "scope_containers": list(ns.aud_containers)},
        )
    if not ns.restricted or table not in RESTRICTED_ONLY:
        return _refused(table)
    r = reach(table, ns.aud_containers, ns.aud_values, audience_column=audience_column)
    if not r.covered:
        return _refused(table)
    if r.whole:
        return ScopeClause("1")
    by_value = f"{a}audience IN {{scope_values:Array(String)}}"
    values = {"scope_values": list(ns.aud_values)}
    if table not in CONTAINER_TABLES:
        return ScopeClause(by_value, values)
    sql = f"{c} IN {{scope_containers:Array(String)}}"
    params = {"scope_containers": list(ns.aud_containers)}
    if r.values:
        sql, params = f"{sql} OR {by_value}", params | values
    return ScopeClause(f"({sql})", params)


def bugs_scope(ns: TrackerNamespace, *, audience_column: bool = False) -> ScopeClause:
    """The cross-source bug view's predicate: it has no `is_private` column, its `source`
    names each row's class. A standard namespace reads its repositories' public issues; a
    restricted one also their private issues in its declared containers, and the
    incidents and escalations its audience reaches."""
    c = _container("")
    repos = {"scope_repos": list(ns.repos)}
    public = f"source = 'github_issue' AND {c} IN {{scope_repos:Array(String)}}"
    if not ns.restricted:
        return ScopeClause(public, repos)
    reached = f"{c} IN {{scope_containers:Array(String)}}"
    params = {**repos, "scope_containers": list(ns.aud_containers)}
    if audience_column and ns.aud_values:
        reached = f"{reached} OR audience IN {{scope_values:Array(String)}}"
        params["scope_values"] = list(ns.aud_values)
    private = (
        f"source = 'github_issue_private' AND {c} IN {{scope_repos:Array(String)}}"
        f" AND {c} IN {{scope_containers:Array(String)}}"
    )
    restricted = f"source IN ('core_incident', 'support_case') AND ({reached})"
    return ScopeClause(f"(({public}) OR ({private}) OR ({restricted}))", params)


def scope_digest(repos: Sequence[str], restricted: bool, audience: Audience | None) -> str:
    """A namespace's scope as 16 hex characters: a cached read is keyed on it, so a
    changed repository list or audience never serves a row read under the old one."""
    data = {
        "repos": sorted(repos),
        "restricted": bool(restricted),
        "audience": audience.model_dump() if audience is not None else None,
    }
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()[:16]


__all__ = [
    "AUDIENCE_MAX",
    "CONTAINERLESS",
    "CONTAINER_TABLES",
    "ITEM_TABLES",
    "RESTRICTED_ONLY",
    "Audience",
    "Reach",
    "ScopeClause",
    "bugs_scope",
    "reach",
    "restricted_repo",
    "scope_digest",
    "scope_sql",
    "settings_held",
]
