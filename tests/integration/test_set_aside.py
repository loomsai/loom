"""memory.set_aside end to end.

A set-aside row stays served and findable with its label, and a restore takes the label
off and keeps the status. A plain fact is refused as no kind. A re-record of a set-aside
hypothesis, a stated status and a move each keep the set-aside, a moved decision keeps
the class its writer's trace implies, and a decision serves its kind state only while it
is set aside, though a restore's answer still carries it. A namespace.rollback to before
a decision's set-aside takes it back on a version that carries the op's prefix.
A redaction drops the note from the versions it rewrites while the live head keeps
its own. Each version the op writes keeps the head's class, names the caller as its
actor and stores its trace with the op's prefix, which no answer serves: `memory.get`
and `memory.history` serve the writer's trace, and `TRACE_BODY_SQL` reads what
`trace_body` reads on the stored rows.

Runs against a real Control Plane + ClickHouse (LOOM_BASE_URL), under either storage
authority; the fake embedder and LLM do.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, date, datetime
from typing import Any

import pytest

from server.memory.domain.delete_marks import SET_ASIDE_TRACE, TRACE_BODY_SQL, trace_body
from tests.integration._eventually import eventually
from tests.integration.kinds_ops import (
    AGENT,
    KindsNamespace,
    kinds_namespace,
    record_hypothesis,
    set_aside,
)

pytestmark = pytest.mark.asyncio

NAME = "warm cache"
KEY = "hyp:warm-cache"
CLAIM = "Warming the cache before a deploy halves the first-minute latency"
QUERY = "warming the cache before a deploy"
NOTE = "infra budget cut"
TRACE = "run:cache-1"


@pytest.fixture
async def ns(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[KindsNamespace]:
    async with kinds_namespace(control_plane_url, mint_test_token, "setaside") as opened:
        yield opened


async def _get(ns: KindsNamespace, key: str = KEY) -> dict[str, Any]:
    got = await ns.call("memory.get", memory_key=key)
    assert got["found"], got
    return got


def _today(on: str) -> date:
    """The day a set-aside answer names, checked to be today in UTC (or yesterday, for a
    call that crossed midnight)."""
    day = date.fromisoformat(on)
    assert 0 <= (datetime.now(UTC).date() - day).days <= 1, on
    return day


def _stored(ch_client: Any, org: str, key: str) -> list[dict[str, Any]]:
    """Every stored version of `key` in `org`, oldest first: its trace, tags, actor and
    class, and the trace `TRACE_BODY_SQL` reads from it (`body`)."""
    return list(
        ch_client.query(
            "SELECT source_trace, tags, actor, source_class, "
            f"{TRACE_BODY_SQL} AS body FROM loom.memory_versions "
            "WHERE org = {org:String} AND memory_key = {key:String} "
            "ORDER BY version LIMIT 1 BY version",
            parameters={"org": org, "key": key},
        ).named_results()
    )


async def test_set_aside_labels_the_row_and_restore_clears_it(ns: KindsNamespace) -> None:
    written = await record_hypothesis(ns.agent, name=NAME, claim=CLAIM)
    out = await set_aside(ns.agent, KEY, "constraint", NOTE)
    assert out["rows"] == [
        {
            "memory_id": written["memory_id"],
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "changed": True,
        }
    ]
    aside = out["kind_state"]["set_aside"]
    assert (aside["reason"], aside["note"]) == ("constraint", NOTE), out
    day = _today(aside["on"])
    assert out["notes_settled"] == []
    label = f'(set aside: a constraint, "{NOTE}", {day.day} {day:%b})'

    got = await _get(ns)
    assert got["kind_state"]["set_aside"] == aside and got["kind_state"]["status"] == "open"
    answer = await ns.searched({KEY}, QUERY, render="reader")
    assert label in answer["reader_block"], answer["reader_block"]

    again = await set_aside(ns.agent, KEY, "constraint", NOTE)
    assert [r["changed"] for r in again["rows"]] == [False]

    restored = await set_aside(ns.agent, KEY, None, restore=True)
    assert [r["changed"] for r in restored["rows"]] == [True]
    assert restored["kind_state"]["set_aside"] is None
    got = await _get(ns)
    assert got["kind_state"]["set_aside"] is None, got["kind_state"]
    assert not [t for t in got["tags"] if t.startswith("set-aside")], got["tags"]

    async def _unlabelled() -> bool:
        found = await ns.search(QUERY, render="reader")
        return KEY in str(found["results"]) and "(set aside" not in found["reader_block"]

    await eventually(_unlabelled, max_wait=20.0, description="the label gone from the search")


async def test_a_plain_fact_answers_not_a_kind(ns: KindsNamespace) -> None:
    from loom.errors import ValidationError

    await ns.set("deploy-window", "Deploys go out before noon.", "semantic")
    with pytest.raises(ValidationError) as refused:
        await set_aside(ns.agent, "deploy-window", "scope")
    assert refused.value.detail["reason"] == "not_a_kind", refused.value.detail
    got = await _get(ns, "deploy-window")
    assert "kind_state" not in got and not [t for t in got["tags"] if "set-aside" in t]


async def test_re_recording_a_set_aside_hypothesis_keeps_it_set_aside(
    ns: KindsNamespace,
) -> None:
    await record_hypothesis(ns.agent, name=NAME, claim=CLAIM)
    await set_aside(ns.agent, KEY, "scope")
    again = await record_hypothesis(
        ns.agent, name=NAME, claim=CLAIM, rationale="measured on the staging fleet"
    )
    assert again["kind_state"]["set_aside"]["reason"] == "scope", again["kind_state"]
    got = await _get(ns)
    assert got["kind_state"]["set_aside"]["reason"] == "scope", got["kind_state"]
    assert "measured on the staging fleet" in got["value"]


async def test_a_set_aside_hypothesis_keeps_its_status(ns: KindsNamespace) -> None:
    await record_hypothesis(ns.agent, name=NAME, claim=CLAIM, status="refuted")
    out = await set_aside(ns.agent, KEY, "priority")
    state = out["kind_state"]
    assert (state["status"], state["status_by"]) == ("refuted", "writer"), state
    assert state["set_aside"]["reason"] == "priority"
    restored = await set_aside(ns.agent, KEY, None, restore=True)
    state = restored["kind_state"]
    assert (state["status"], state["status_by"], state["set_aside"]) == (
        "refuted",
        "writer",
        None,
    ), state
    got = await _get(ns)
    assert (got["kind_state"]["status"], got["kind_state"]["set_aside"]) == ("refuted", None)


async def test_moving_a_set_aside_row_keeps_it_set_aside(
    ns: KindsNamespace, ch_client: Any
) -> None:
    key, moved, trace = "dec:cache-warmup", "dec:cache-warmup-moved", "conversation:cache-1"
    await ns.set(key, "We warm the cache before each deploy", "decision", source_trace=trace)
    await set_aside(ns.agent, key, "priority")
    await ns.call("memory.move", from_key=key, to_key=moved)

    got = await _get(ns, moved)
    assert got["kind_state"]["set_aside"]["reason"] == "priority", got
    assert got["source_trace"] == trace, got["source_trace"]
    # The moved decision is stored with the prefix, so the ladder still reads its state,
    # and keeps the class its writer's trace implies.
    stored = _stored(ch_client, ns.org, moved)
    assert [(r["source_trace"], r["source_class"]) for r in stored[-1:]] == [
        (f"{SET_ASIDE_TRACE}{trace}", "extracted")
    ], stored


async def test_a_set_aside_decision_serves_kind_state_and_a_restored_one_does_not(
    ns: KindsNamespace,
) -> None:
    key = "dec:cache-warmup"
    await ns.set(key, "We warm the cache before each deploy", "decision")
    assert "kind_state" not in await _get(ns, key)

    out = await set_aside(ns.agent, key, "scope")
    assert (out["kind_state"]["kind"], out["kind_state"]["status"]) == ("decision", "decided")
    got = await _get(ns, key)
    assert got["kind_state"]["set_aside"]["reason"] == "scope", got

    restored = await set_aside(ns.agent, key, None, restore=True)
    assert (
        restored["kind_state"] | {"kind": "decision", "set_aside": None} == (restored["kind_state"])
    ), restored
    assert "kind_state" not in await _get(ns, key)


async def test_a_rollback_across_a_set_aside_stores_the_prefix(
    ns: KindsNamespace, ch_client: Any
) -> None:
    key = "dec:cache-warmup"
    await ns.set(key, "We warm the cache before each deploy", "decision", source_trace=TRACE)
    # Versions are dated to the nanosecond; the rollback's `as_of` to the second.
    await asyncio.sleep(1.1)
    as_of = datetime.now(UTC)
    await asyncio.sleep(1.1)
    await set_aside(ns.agent, key, "scope")

    out = await ns.call(
        "namespace.rollback", as_of=as_of.isoformat(), dry_run=False, memory_keys=[key]
    )
    assert (out["reinstate"], out["remove"]) == (1, 0), out
    got = await _get(ns, key)
    assert "kind_state" not in got and got["source_trace"] == TRACE, got
    # The version that takes the set-aside back says so, as a restore's does.
    stored = _stored(ch_client, ns.org, key)
    assert [r["source_trace"] for r in stored] == [TRACE, *[f"{SET_ASIDE_TRACE}{TRACE}"] * 2]


async def test_redact_drops_the_note_from_the_versions_it_rewrites(
    ns: KindsNamespace, ch_client: Any
) -> None:
    first = await ns.set(KEY, CLAIM, "hypothesis")
    await set_aside(ns.agent, KEY, "constraint", NOTE)
    revised = f"{CLAIM}, measured on staging"
    await ns.set(KEY, revised, "hypothesis")
    note = f"set-aside-note:{NOTE}"

    named = {"org": ns.org, "memory_id": first["memory_id"], "version": str(first["version"])}
    redacted = await ns.agent.transport.post(
        "/v1/memory.redact", {**named, "reason": "quoted a figure"}
    )
    assert redacted["redacted"], redacted

    history = (await ns.call("memory.history", memory_key=KEY))["rows"]
    by_text = {row["value"]: row for row in history if row["redacted_at"] is None}
    assert list(by_text) == [revised], history
    assert note in by_text[revised]["tags"]
    scrubbed = [row for row in history if row["redacted_at"] is not None]
    # The first write and the set-aside's copy of its text.
    assert len(scrubbed) == 2, history
    assert all(note not in row["tags"] for row in scrubbed), scrubbed
    assert any("set-aside:constraint" in row["tags"] for row in scrubbed), scrubbed
    got = await _get(ns)
    assert got["kind_state"]["set_aside"]["note"] == NOTE, got["kind_state"]

    stored = _stored(ch_client, ns.org, KEY)
    assert [note in r["tags"] for r in stored] == [False, False, True], stored


async def test_a_set_aside_head_serves_its_writers_trace(
    ns: KindsNamespace, ch_client: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    from loom import Agent

    await ns.set(KEY, CLAIM, "hypothesis", source_trace=TRACE, source_class="external")
    # Another writer sets the row aside and restores it.
    token = mint_test_token(
        org=ns.org, namespaces=[ns.namespace], roles=["writer"], subject="curator"
    )
    async with Agent(
        org=ns.org, namespace=ns.namespace, agent=AGENT, base_url=control_plane_url, api_key=token
    ) as curator:
        await set_aside(curator, KEY, "priority")
        await set_aside(curator, KEY, None, restore=True)

    assert (await _get(ns))["source_trace"] == TRACE
    history = (await ns.call("memory.history", memory_key=KEY))["rows"]
    assert [row["source_trace"] for row in history] == [TRACE] * 3, history

    # Each set-aside version keeps the claim's class and names its own writer.
    stored = _stored(ch_client, ns.org, KEY)
    assert [(r["source_trace"], r["actor"], r["source_class"]) for r in stored] == [
        (TRACE, "process:test-suite", "external"),
        (f"{SET_ASIDE_TRACE}{TRACE}", "process:curator", "external"),
        (f"{SET_ASIDE_TRACE}{TRACE}", "process:curator", "external"),
    ], stored
    # The SQL twin of `trace_body` reads the same trace from every stored row.
    assert [r["body"] for r in stored] == [trace_body(r["source_trace"]) for r in stored]
