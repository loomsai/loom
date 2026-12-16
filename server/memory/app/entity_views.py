"""What `entity.decide` and `entity.history` share: the stored form of an asked name,
reads of many names in parts, and the wire views of a cluster's members, a decision and
a hidden name's `not_entity`."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Final, cast

from server.core.ch_params import chunks
from server.core.errors import ValidationError
from server.memory.api.models_entity import (
    ClusterMember,
    ClusterView,
    DecisionKind,
    DecisionView,
    HiddenRef,
    PersonDecisionRef,
)
from server.memory.domain.entity_identity import (
    Cluster,
    Decision,
    Facts,
    confidence_band,
    cut,
    strategy_label,
)
from server.memory.domain.graph_quality import canonical_entity_text, is_lexical_junk_entity
from server.memory.store.entity_identity import DecisionRow

# not a setting: the members a cluster view or an entity lists; agents read them too
MEMBERS_SHOWN: Final = 50


def stored_name(raw: str, field: str) -> str:
    """`raw` as a write stores it; '' when it was not sent. A name with no stored form
    (empty, a function word or too long) is refused."""
    if not raw.strip():
        return ""
    name = canonical_entity_text(raw)
    if not name or is_lexical_junk_entity(name):
        raise ValidationError(
            f"{field} {raw!r} is no entity name: it is empty, a function word or too long",
            reason="name_invalid",
            field=field,
        )
    return name


async def by_parts[T](read: Callable[[list[str]], Awaitable[T]], names: Iterable[str]) -> list[T]:
    """`read` of `names` in parts that each fit one bound parameter, run concurrently."""
    return list(await asyncio.gather(*(read(part) for part in chunks(sorted(set(names))))))


def ref(d: Decision) -> PersonDecisionRef:
    return PersonDecisionRef(
        decision_id=d.decision_id,
        decision=cast(DecisionKind, d.kind),
        actor=d.actor,
        decided_at=d.decided_at,
    )


def hidden_ref(d: Decision, reasons: Mapping[str, str]) -> HiddenRef:
    return HiddenRef(
        decision_id=d.decision_id,
        by=d.actor,
        at=d.decided_at,
        reason=reasons.get(d.decision_id, ""),
    )


def decision_view(row: DecisionRow) -> DecisionView:
    """One person decision as a listing shows it."""
    d = row.decision()
    revoked = row.revoked_at is not None
    return DecisionView(
        decision_id=row.decision_id,
        decision=cast(DecisionKind, row.kind),
        names=list(d.names()),
        display_name=d.display() if row.kind == "same" else None,
        reason=row.reason,
        actor=row.actor,
        decided_at=row.decided_at,
        revoked_by=row.revoked_by if revoked else None,
        revoked_at=row.revoked_at,
        revoke_reason=row.revoke_reason if revoked else None,
    )


def by_id(rows: Iterable[DecisionRow]) -> dict[str, DecisionRow]:
    """Decision rows once per decision: a read by name returns a decision once per name
    it names."""
    return {r.decision_id: r for r in rows}


def shown(cluster: Cluster, first: Iterable[str], degree: Mapping[str, int]) -> list[str]:
    """The cluster's names a view lists: `first` (those in the cluster), then the rest by
    graph degree, at most `MEMBERS_SHOWN`."""
    inside = set(cluster.names)
    lead = [n for n in dict.fromkeys(first) if n in inside]
    rest = sorted(inside - set(lead), key=lambda n: (-degree.get(n, 0), n))
    return [*lead, *rest][:MEMBERS_SHOWN]


def members(
    facts: Facts,
    cluster: Cluster,
    names: Iterable[str],
    reasons: Mapping[str, str] | None = None,
) -> list[ClusterMember]:
    """`names` of `cluster` as members: how each reads with the display name (the map's
    join, or a person's `same` on its star), and the `not_entity` that hides it."""
    flat = cut(facts, cluster.names)
    display_head = flat.get(cluster.display_name, cluster.display_name)
    sames = [d for d in reversed(facts.decisions.ordered) if d.kind == "same"]
    out = []
    for name in names:
        head = flat.get(name, name)
        row = facts.forward.get(name)
        hidden = cluster.hidden.get(name)
        member = ClusterMember(
            name=name,
            degree=facts.degree.get(name, 0),
            hidden=hidden_ref(hidden, reasons or {}) if hidden else None,
        )
        if head != name and row is not None:
            member.source = "automatic"
            member.strategy_label = strategy_label(row.strategy)
            member.confidence_band = confidence_band(row.confidence)
            member.confidence = row.confidence
        elif head != display_head:
            member.source = "person"
            member.decision_id = next(
                (d.decision_id for d in sames if name in (flat.get(d.entity), flat.get(d.other))),
                None,
            )
        out.append(member)
    return out


def cluster_view(
    facts: Facts,
    by_name: Mapping[str, Cluster],
    name: str,
    first: Iterable[str],
    reasons: Mapping[str, str] | None = None,
) -> ClusterView:
    """The cluster of `name` as a decision's preview shows it."""
    cluster = by_name.get(name)
    if cluster is None:
        return ClusterView(display_name=name, members=[ClusterMember(name=name)], members_total=1)
    listed = shown(cluster, first, facts.degree)
    return ClusterView(
        display_name=cluster.display_name,
        members=members(facts, cluster, listed, reasons),
        members_total=len(cluster.names),
    )
