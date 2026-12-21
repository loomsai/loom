"""The upstream budget a source's calls draw from: its credential and its kind, and the
scopes its entry points open (docs/architecture/upstream-budgets.md).

A sync turn, a scheduled check or a push renewal opens `sync_scope`: it draws in the
`sync` class, at `LOOM_UPSTREAM_BUDGET_SYNC_WEIGHT` whatever its principal names, and
waits out a refusal of at most `SYNC_MAX_WAIT_S`. An op opens `live_scope`: it draws in
the `live` class as the caller and waits out each refusal of at most
`upstream_draw.LIVE_WAIT_S`; the op's deadline, where it has one, bounds the total wait,
and its probe bounds its own draws by its time bound (`source_probes`). A live search
leg, and the renewal of its hits, draw on the same budget (`key_parts`) at the same
declared rate in the scope the live broker opens. `knowledge.source.add` draws before the
source exists, on `adding_scope`, at the rate it declares. Each source draws from its own
budgets, and the sources of one account connection from the connection's: two sources
holding copies of one credential have a budget each. A namespace administrator may
declare a source's rate (`declared_of`), which replaces its client's documented rate for
each method class it covers; every scope on the source's budget carries it, since each
draw stores the limit it ran at. A class with neither runs at the unknown-limit rate
until a response reports the upstream's own. A source assigned to a worker draws nothing
here: its worker paces its own calls to a reservation on the budget of its connection
(`source_worker_budget`).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from types import MappingProxyType
from typing import Any, Final

from server.auth.single_user import acting_subject
from server.clients import slack, upstream_draw
from server.core import upstream_budget
from server.core.errors import BadConfigError
from server.core.upstream_budget import Declared
from server.knowledge.domain import rate_budget
from server.knowledge.domain.sources import KnowledgeSource, is_assigned

SYNC_MAX_WAIT_S = 10.0  # not a setting: a sync turn waits out a refusal this long at most
# Who a live call draws as when no token names its caller: a deployment that runs without
# authentication serves one caller.
ANONYMOUS = "anonymous"


# The method classes each kind's client draws its budget as; a kind not named draws one,
# `default`.
METHOD_CLASSES: Final[Mapping[str, frozenset[str]]] = MappingProxyType(
    {"slack": slack.METHOD_CLASSES}
)
_DEFAULT_CLASSES: Final = frozenset({"default"})


def method_classes(kind: str) -> frozenset[str]:
    """The method classes a `kind` source's client draws as."""
    return METHOD_CLASSES.get(kind, _DEFAULT_CLASSES)


def check_rate_budget(kind: str, budget: Mapping[str, Any]) -> None:
    """Refuse a declared rate that would bind no draw: one naming a method class a `kind`
    source's client never sends, or a burst with no rate to shape; and a burst that would
    hold the budget back longer than `rate_budget.HOLD_MAX_S` at the lowest rate it
    shapes."""
    known = method_classes(kind)
    for name in budget.get("classes") or {}:
        if name not in known:
            raise BadConfigError(
                f"rate_budget.classes: {name!r} is not a method class of a {kind} source; "
                f"one of: {', '.join(sorted(known))}",
                reason="rate_budget",
            )
    if (burst := budget.get("burst")) is None:
        return
    if not (cap := rate_budget.burst_max(budget)):
        raise BadConfigError(
            "rate_budget.burst: set declared_rps or classes beside it; a burst alone binds "
            "no request",
            reason="rate_budget",
        )
    if burst > cap:
        raise BadConfigError(
            f"rate_budget.burst: at most {rate_budget.millionths(cap)} at the lowest rate "
            "declared: a burst holds the budget back burst/rate seconds, "
            f"{rate_budget.HOLD_MAX_S:g} at most",
            reason="rate_budget",
        )


def declared_of(
    src: KnowledgeSource, detail: Mapping[str, Any] | None = None
) -> dict[str, Declared]:
    """Each method class's declared limit from the source's declared rate: a native
    source's from its options, a source assigned to a worker's from its sync detail
    (`detail`, the state the caller read); {} when none is set."""
    stored = (
        rate_budget.parsed((detail or {}).get(rate_budget.DETAIL_KEY))
        if is_assigned(src)
        else src.rate_budget
    )
    return _declared(src.kind, stored or {})


def _declared(kind: str, budget: Mapping[str, Any]) -> dict[str, Declared]:
    """Each method class's limit in a `kind` source's declared rate `budget`, as stored:
    `declared_rps` is the rate of every class `classes` does not name."""
    burst = budget.get("burst")
    every = (
        {c: Declared(budget["declared_rps"], burst) for c in method_classes(kind)}
        if "declared_rps" in budget
        else {}
    )
    return every | {c: Declared(rps, burst) for c, rps in budget.get("classes", {}).items()}


def key_parts(src: KnowledgeSource) -> tuple[str, str]:
    """(credential id, upstream) of the budgets `src`'s calls draw from. A source assigned
    to a worker is read through the worker subject's own connection (`connection_id`, the
    subject's id for it), so its subject names the connection too, by its digest: every
    turn on one worker connection shares one budget, and no subject is stored in clear."""
    connection = src.connection_id
    if is_assigned(src):
        connection = f"{upstream_budget.share_key(src.worker_subject)}/{connection}"
    credential = upstream_draw.credential_ref(connection_id=connection, source_id=src.source_id)
    return credential, src.kind


@contextmanager
def sync_scope(
    src: KnowledgeSource, *, deadline: float, principal: str = "sync"
) -> Iterator[upstream_draw.DrawScope]:
    """The scope of a background turn on `src` that waits for the budget until
    `deadline` (time.monotonic())."""
    credential, upstream = key_parts(src)
    with upstream_draw.scope(
        src.org,
        "sync",
        credential_id=credential,
        upstream=upstream,
        principal=principal,
        declared=declared_of(src),
        deadline=deadline,
        max_wait_s=SYNC_MAX_WAIT_S,
    ) as s:
        yield s


@contextmanager
def live_scope(
    src: KnowledgeSource, *, deadline: float | None = None, principal: str | None = None
) -> Iterator[upstream_draw.DrawScope]:
    """The scope of a caller's read of `src`, drawn as `principal` (the caller's subject
    by default). It waits out each refusal for `upstream_draw.LIVE_WAIT_S` at most;
    `deadline` (time.monotonic()), when one is given, bounds the total wait."""
    credential, upstream = key_parts(src)
    with _live(
        src.org,
        credential,
        upstream,
        deadline=deadline,
        principal=principal,
        declared=declared_of(src),
    ) as s:
        yield s


@contextmanager
def adding_scope(
    org: str,
    namespace: str,
    name: str,
    kind: str,
    *,
    source_id: str,
    dry_run: bool,
    budget: Mapping[str, Any],
) -> Iterator[upstream_draw.DrawScope]:
    """The live scope of `knowledge.source.add`'s probes, which run before the source
    exists, at the declared rate the add stores (`budget`, {} for none). An add draws on
    the budget of `source_id`, the id it gives the source, which its turns draw on, so
    what the probes spend holds its first turns back and a pause they learn stays with it.
    A dry run stores no source: it draws on the budgets of the namespace and name it
    checks, so the checks before an add, however many, leave one set of budgets behind
    rather than a set each."""
    if dry_run:
        named = json.dumps([namespace, name], separators=(",", ":")).encode()
        # A fixed width whatever the names' length, under a prefix no source's id takes.
        credential = f"checking:{hashlib.sha256(named).hexdigest()}"
    else:
        credential = upstream_draw.credential_ref(connection_id="", source_id=source_id)
    with _live(
        org, credential, kind, deadline=None, principal=None, declared=_declared(kind, budget)
    ) as s:
        yield s


@contextmanager
def _live(
    org: str,
    credential: str,
    upstream: str,
    *,
    deadline: float | None,
    principal: str | None,
    declared: Mapping[str, Declared] | None = None,
) -> Iterator[upstream_draw.DrawScope]:
    with upstream_draw.scope(
        org,
        "live",
        credential_id=credential,
        upstream=upstream,
        principal=principal or acting_subject() or ANONYMOUS,
        declared=declared,
        deadline=deadline,
        max_wait_s=upstream_draw.LIVE_WAIT_S,
    ) as s:
        yield s
