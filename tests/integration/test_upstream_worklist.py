"""The worklist's `upstream_changed` kind, `memory.health`'s upstream count and
`memory.backlinks`' `dependents_total` against a live ClickHouse: the memories resting on
a changed upstream are listed under that upstream, newest change first, one entry each
row; writing their links again empties the kind; health counts them and backlinks counts
the links of the memories resting on a key. A deleted upstream lists `retired`, one whose
expiry passed `expired`, and one set again after its expiry `revised`; a verification of
an upstream lists no key, and a walk over many windows finds each note once.

Handlers run in-process; skips without LOOM_CH_HOST (house rule).
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.errors import ValidationError
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("upstream-worklist")
AGENT = "claude-code"
KIND = "upstream_changed"


@pytest.fixture
async def ns() -> str:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core.ch import get_client

    await get_client().connect()
    return f"upstream-wl-{uuid.uuid4().hex[:8]}"


async def _set(namespace: str, key: str, value: str, **more: Any) -> Any:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    return await handle_memory_set(
        MemorySetInput(
            org=ORG, namespace=namespace, agent=AGENT, memory_key=key, value=value, **more
        )
    )


async def _link(namespace: str, from_key: str, to_key: str) -> None:
    from server.memory.api.models_graph import MemoryLinkInput
    from server.memory.app.ops import handle_memory_link

    out = await handle_memory_link(
        MemoryLinkInput(
            org=ORG, namespace=namespace, from_key=from_key, to_key=to_key, relation="depends_on"
        )
    )
    assert out.linked


async def _rest(namespace: str, upstream_key: str, dependents: list[str], **more: Any) -> None:
    """`upstream_key` and the memories resting on it, linked; the second the links were
    written has passed."""
    await _set(namespace, upstream_key, f"What {upstream_key} says first.")
    for key in dependents:
        await _set(namespace, key, f"{key} rests on {upstream_key}.", **more)
        await _link(namespace, key, upstream_key)
    await asyncio.sleep(1.1)


async def _worklist(namespace: str, **more: Any) -> Any:
    from server.identity.api.models_worklist import NamespaceWorklistInput
    from server.identity.app.namespace_worklist import handle_namespace_worklist

    out = await handle_namespace_worklist(
        NamespaceWorklistInput(org=ORG, namespace=namespace, **({"kinds": [KIND]} | more))
    )
    (kind,) = [k for k in out.kinds if k.kind == KIND]
    return kind, [e for e in out.entries if e.kind == KIND]


async def _health(namespace: str) -> Any:
    from server.memory.api.models_admin import MemoryHealthInput
    from server.memory.app.health import handle_memory_health

    out = await handle_memory_health(MemoryHealthInput(org=ORG, namespace=namespace))
    return out.staleness


async def _dependents(namespace: str, key: str) -> int:
    from server.memory.api.models_temporal import MemoryBacklinksInput
    from server.memory.app.curation import handle_memory_backlinks

    out = await handle_memory_backlinks(
        MemoryBacklinksInput(org=ORG, namespace=namespace, agent=AGENT, memory_key=key)
    )
    return out.dependents_total


async def test_twelve_dependents_list_under_their_upstream_and_a_relink_settles_them(
    ns: str,
) -> None:
    dependents = [f"decisions/{n:02d}" for n in range(12)]
    await _rest(ns, "assumption/pg", dependents)
    kind, entries = await _worklist(ns)
    assert (kind.total, kind.groups_total, entries) == (0, 0, [])
    revised = await _set(ns, "assumption/pg", "What assumption/pg says now.")
    kind, entries = await _worklist(ns, limit=100)
    assert (kind.total, kind.capped, kind.groups_total) == (12, False, 1)
    assert sorted(e.target_key for e in entries) == dependents
    for e in entries:
        assert e.upstream is not None
        assert (e.upstream.key, e.upstream.memory_id) == ("assumption/pg", str(revised.memory_id))
        assert (e.upstream.change, e.upstream.relation, e.state) == (
            "revised",
            "depends_on",
            "revised",
        )
        assert e.upstream.version_then != e.upstream.version_now
        assert (e.agent, e.user_id, e.session_id) == (AGENT, "-", "-")
        assert e.upstream_dependents_flagged == 12
    # Writing each link again settles them all, and a list read right after shows it.
    for key in dependents:
        await _link(ns, key, "assumption/pg")
    kind, entries = await _worklist(ns)
    assert (kind.total, entries) == (0, [])


async def test_entries_spread_across_upstreams_and_an_upstream_key_lists_one(ns: str) -> None:
    await _rest(ns, "up/a", ["a/0", "a/1", "a/2"])
    await _rest(ns, "up/b", ["b/0", "b/1"])
    await _rest(ns, "up/c", ["c/0"])
    for key in ("up/a", "up/b", "up/c"):
        await _set(ns, key, f"What {key} says now.")
    kind, entries = await _worklist(ns, limit=4)
    assert (kind.total, kind.groups_total, kind.truncated) == (6, 3, True)
    # One entry of every upstream before a second of any, newest change first, and an
    # upstream's entries together.
    assert [(e.upstream.key, e.target_key) for e in entries if e.upstream] == [
        ("up/c", "c/0"),
        ("up/b", "b/0"),
        ("up/b", "b/1"),
        ("up/a", "a/0"),
    ]
    kind, entries = await _worklist(ns, upstream_key="up/a")
    assert (kind.total, kind.groups_total) == (3, 1)
    assert sorted(e.target_key for e in entries) == ["a/0", "a/1", "a/2"]
    with pytest.raises(ValidationError):
        await _worklist(ns, kinds=None, upstream_key="up/a")


async def test_two_users_copies_at_one_key_are_two_entries(ns: str) -> None:
    await _rest(ns, "policy/refunds", ["notes/refunds"], user_id="u1")
    await _set(ns, "notes/refunds", "notes/refunds rests on policy/refunds.", user_id="u2")
    await asyncio.sleep(1.1)
    await _set(ns, "policy/refunds", "Refunds take five days now.")
    _, entries = await _worklist(ns)
    assert sorted((e.target_key, e.user_id) for e in entries) == [
        ("notes/refunds", "u1"),
        ("notes/refunds", "u2"),
    ]


async def test_health_counts_the_notes_and_backlinks_the_dependents(ns: str) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await _set(ns, "plain/fact", "Nothing rests on anything here.")
    staleness = await _health(ns)
    assert (staleness.upstream_edges, staleness.upstream_flagged) == (False, 0)
    await _rest(ns, "assumption/pg", ["decisions/a", "decisions/b", "decisions/c"])
    assert await _dependents(ns, "assumption/pg") == 3
    await _set(ns, "assumption/pg", "What assumption/pg says now.")
    staleness = await _health(ns)
    assert (
        staleness.upstream_edges,
        staleness.upstream_flagged,
        staleness.upstream_flagged_lower_bound,
    ) == (True, 3, False)
    await handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=ns, agent=AGENT, memory_key="decisions/a")
    )
    assert await _dependents(ns, "assumption/pg") == 2


async def test_a_deleted_upstream_lists_retired(ns: str) -> None:
    from server.memory.api.models_crud import MemoryDeleteInput
    from server.memory.app.handlers import handle_memory_delete

    await _rest(ns, "policy/old", ["notes/refunds"])
    await handle_memory_delete(
        MemoryDeleteInput(org=ORG, namespace=ns, agent=AGENT, memory_key="policy/old")
    )
    kind, entries = await _worklist(ns)
    assert (kind.total, [(e.target_key, e.state) for e in entries]) == (
        1,
        [("notes/refunds", "retired")],
    )


async def test_an_upstream_whose_expiry_passed_lists_expired(ns: str) -> None:
    await _set(ns, "promo/q1", "The promo runs this quarter.", ttl_seconds=3)
    await _set(ns, "pricing/page", "pricing/page rests on promo/q1.")
    await _link(ns, "pricing/page", "promo/q1")
    # No version is written when the expiry passes: the prefilter reads the time itself.
    await asyncio.sleep(3.5)
    kind, entries = await _worklist(ns)
    assert (kind.total, [(e.target_key, e.state) for e in entries]) == (
        1,
        [("pricing/page", "expired")],
    )


async def test_an_upstream_set_again_after_its_expiry_lists_revised(ns: str) -> None:
    first = await _set(ns, "promo/q1", "The promo runs this quarter.", ttl_seconds=1)
    await asyncio.sleep(2.1)
    # Linked once the upstream's expiry passed, before a sweep deleted it.
    await _set(ns, "pricing/page", "pricing/page rests on promo/q1.")
    await _link(ns, "pricing/page", "promo/q1")
    await asyncio.sleep(1.1)
    # The same text again serves the row again, under the same id and hash: only its
    # expiry differs from the version before.
    again = await _set(ns, "promo/q1", "The promo runs this quarter.")
    assert (again.memory_id, again.content_sha256) == (first.memory_id, first.content_sha256)
    kind, entries = await _worklist(ns)
    assert (kind.total, [(e.target_key, e.state) for e in entries]) == (
        1,
        [("pricing/page", "revised")],
    )


async def test_a_verification_of_an_upstream_lists_no_key(ns: str) -> None:
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.api.models_crud import MemoryVerifyInput
    from server.memory.app.verify import handle_memory_verify
    from server.memory.store.upstream_reads import changed_upstreams

    up = await _set(ns, "policy/a", "What policy/a says.")
    await asyncio.sleep(1.1)
    since = {"policy/a": datetime.now(UTC).replace(microsecond=0)}
    await asyncio.sleep(1.1)
    verified = await handle_memory_verify(
        MemoryVerifyInput(org=ORG, memory_id=str(up.memory_id), actor="process:ada")
    )
    assert verified.changed
    # A version whose claim equals the one before it lists nothing.
    assert await changed_upstreams(ORG, ns, since, scope=WHOLE_NAMESPACE, limit=10) == []
    await _set(ns, "policy/a", "What policy/a says now.")
    changed = await changed_upstreams(ORG, ns, since, scope=WHOLE_NAMESPACE, limit=10)
    assert [key for key, _ in changed] == ["policy/a"]


async def test_a_walk_of_many_windows_finds_every_note_once(
    ns: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import upstream_worklist
    from server.memory.store import operator_edges

    await _rest(ns, "up/a", ["a/0", "a/1", "a/2"])
    await _rest(ns, "up/b", ["b/0", "b/1"])
    for key in ("up/a", "up/b"):
        await _set(ns, key, f"What {key} says now.")
    ends: list[str | None] = []
    window_end = operator_edges.window_end

    async def counted_end(*args: Any, **kwargs: Any) -> str | None:
        ends.append(end := await window_end(*args, **kwargs))
        return end

    monkeypatch.setattr(operator_edges, "window_end", counted_end)
    monkeypatch.setattr(upstream_worklist, "SCAN_ROWS", 1)
    kind, entries = await _worklist(ns, limit=100)
    # Windows of two link rows each: ("", a/1], (a/1, b/0], then (b/0, the end).
    assert ends == ["a/1", "b/0", None]
    assert (kind.total, kind.capped, kind.groups_total) == (5, False, 2)
    assert sorted(e.target_key for e in entries) == ["a/0", "a/1", "a/2", "b/0", "b/1"]
