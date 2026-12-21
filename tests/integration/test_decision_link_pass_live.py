"""The decision-link pass against a live ClickHouse: a document resting on a decision is
marked when the decision is superseded, by a record or by a conflict's resolve; a
confirm keeps it unmarked while another decision changes, and a rewrite to that decision
marks on its next change; a tag edit, a pin, a verification, the same text recorded
again and a proposal decided with the same text mark nothing; a worked outcome keeps the
callout without demoting the section; erasing the decision's namespace leaves no row of
the page naming it and closes the part `decision_gone`; a second pass writes nothing;
and only the memory and record planes make a namespace due.

A defect these fail on: a supersede or a resolve that opens no part or names no
successor, a confirm that a later change of another decision undoes, a rewrite whose
new decision's change opens nothing, a change that moves no claim or outcome opening a
part, a worked outcome that demotes its section, an erasure that leaves a page's mark
rows naming the erased namespace or its part open, a pass that writes again what it
wrote, and a planes read that a chunk insert moves.

Handlers and the pass run in-process; skips without LOOM_CH_HOST.
"""

from __future__ import annotations

import contextlib
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import anchor_reconcile, decision_gate, decision_link_pass
from server.knowledge.domain import marks
from server.knowledge.store import document_marks
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

AGENT = "ada"
S = "kb/retries.md"
BODY = "# Retries\n\nA failed upload part is retried three times.\n"


class _World:
    """One org with a namespace of documents and one of decisions the writer reads."""

    def __init__(self) -> None:
        tag = uuid.uuid4().hex[:6]
        self.org = unique_org("dlpass")
        self.ns, self.dns = f"dl-{tag}", f"dl-shop-{tag}"

    def address(self, key: str) -> str:
        return f"{self.dns}/{key}"


@pytest.fixture
async def world(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_World]:
    """The pass with fresh state, reading only this org, the gate open."""
    os.environ.get("LOOM_CH_HOST") or pytest.skip("needs LOOM_CH_HOST")
    from server.core import org_registry
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    w = _World()

    async def links_open() -> bool:
        return True

    async def these_orgs(refused: Any) -> list[str]:
        return [w.org]  # a pass checks no other test's org

    async def no_org_refused() -> list[str]:
        return []

    monkeypatch.setattr(decision_gate, "links_open", links_open)
    monkeypatch.setattr(decision_link_pass, "_orgs", these_orgs)
    monkeypatch.setattr(anchor_reconcile, "_orgs", lambda: _one(w.org))
    monkeypatch.setattr(decision_link_pass, "_SEEN", OrderedDict())
    monkeypatch.setattr(decision_link_pass, "_THROUGH", {})
    monkeypatch.setattr(decision_link_pass, "_FAILS", {})
    monkeypatch.setattr(decision_link_pass, "_FAILED_NOW", set())
    monkeypatch.setattr(decision_link_pass, "_LAST_CURSOR", None)
    monkeypatch.setattr(org_registry, "work_refused", no_org_refused)
    monkeypatch.setattr(org_registry, "takes_work", lambda org, refused: True)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    yield w


async def _one(org: str) -> list[str]:
    return [org]


@contextlib.contextmanager
def _person(w: _World) -> Iterator[None]:
    """In-process calls in this block run as a person's HTTP request reading both
    namespaces."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.observability import invocation
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="ada@example.com",
            org=w.org,
            namespaces=(w.ns, w.dns),
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        with invocation.bind({"transport": "http"}):
            yield
    finally:
        set_current_auth(before)


async def _decide(
    w: _World, scenario: str, outcome: str = "Retry each part three times.", **kw: Any
) -> str:
    """Records a decision in the decisions namespace; its key."""
    from server.memory.api.models_decision import DecisionRecordInput
    from server.memory.app.decision import handle_decision_record

    out = await handle_decision_record(
        DecisionRecordInput(
            org=w.org,
            namespace=w.dns,
            agent=AGENT,
            category="retries",
            scenario=scenario,
            reasoning="Measured on the upload path.",
            outcome=outcome,
            **kw,
        )
    )
    return out.memory_key


async def _write(w: _World, *keys: str, body: str = BODY) -> Any:
    """Writes S naming `keys` in its `decisions` frontmatter."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    text = "---\ndecisions:\n" + "".join(f"  - {w.address(k)}\n" for k in keys) + "---\n" + body
    with _person(w):
        out = await handle_knowledge_upsert(
            KnowledgeUpsertInput(org=w.org, namespace=w.ns, source_uri=S, content=text)
        )
    assert out.decision_warnings == [], out.decision_warnings
    return out


async def _pass() -> dict[str, Any]:
    out = await decision_link_pass.run()
    assert "idle" not in out, out
    return out


async def _decision_parts(w: _World) -> list[marks.Part]:
    """The parts of S's open decision mark, none without one."""
    reads = (await document_marks.open_reads(w.org, [(w.ns, S)])).get((w.ns, S), [])
    found = [r for r in reads if r.mark.cause == "decision"]
    assert len(found) <= 1, found
    return list(found[0].mark.parts) if found else []


async def _episode_parts(w: _World) -> list[marks.Part]:
    """The parts of every decision episode of S, newest versions."""
    from server.core.ch import get_client

    rows = await get_client().query_all(
        "SELECT parts FROM loom.document_marks FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {u:String} AND cause = 'decision'",
        params={"org": w.org, "ns": w.ns, "u": S},
    )
    return [p for r in rows for p in marks.decode_parts(str(r["parts"]))]


async def _open_parts(w: _World) -> list[marks.Part]:
    return [p for p in await _decision_parts(w) if p["closed_at"] is None]


async def _row(w: _World, key: str) -> dict[str, Any]:
    from server.core.ch import get_client

    row = await get_client().query_one(
        "SELECT toString(memory_id) AS id, value, tags, memory_type FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
        " AND user_id = '-'",
        params={"org": w.org, "ns": w.dns, "key": key},
    )
    assert row is not None, key
    return row


async def _ordinal(w: _World, key: str) -> int:
    from server.memory.app.decision_targets import key_states

    return int((await key_states(w.org, w.dns, [key]))[key].ordinal)


async def _versions(w: _World) -> tuple[int, int, int]:
    """How many versions S's mark rows and edges hold: a pass that writes adds some."""
    from server.core.ch import get_client

    counts = []
    for table in ("loom.document_open_marks", "loom.document_marks", "loom.document_links"):
        row = await get_client().query_one(
            f"SELECT count() AS n FROM {table}"
            " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {u:String}",
            params={"org": w.org, "ns": w.ns, "u": S},
        )
        counts.append(int((row or {}).get("n") or 0))
    return counts[0], counts[1], counts[2]


async def test_supersedes_marks_within_a_pass(world: _World) -> None:
    """AC1: S names D; D2 supersedes D; one pass opens S's decision part for D, superseded,
    naming D2 its successor; a second pass writes nothing."""
    d = await _decide(world, "Retry delay for failed parts")
    await _write(world, d)
    d2 = await _decide(world, "Backoff for failed parts", supersedes=[d])
    out = await _pass()
    (part,) = await _open_parts(world)
    assert (part["key"], part["state"], part["change_kind"]) == (
        world.address(d),
        "deleted",
        "superseded",
    )
    assert part["successor"] == world.address(d2)
    assert out["marks_opened"] == 1
    written = await _versions(world)
    again = await _pass()
    assert await _versions(world) == written
    assert again.get("marks_opened", 0) == again.get("marks_updated", 0) == 0


async def test_conflicts_resolve_marks(world: _World) -> None:
    """AC2: D and D2 conflict; a resolve that keeps D2 supersedes D, which marks S."""
    from server.memory.api.models_conflicts import ConflictsResolveInput
    from server.memory.app.conflicts_ops import handle_conflicts_resolve
    from server.memory.store import lifecycle

    d = await _decide(world, "Where the upload ledger lives", outcome="One Postgres")
    d2 = await _decide(world, "Where the upload ledger is stored", outcome="ClickHouse")
    await _write(world, d)
    await _pass()
    assert await _open_parts(world) == []
    ids = {k: (await _row(world, k))["id"] for k in (d, d2)}
    peers = {ids[d]: ids[d2], ids[d2]: ids[d]}
    await lifecycle.write_versions_by_ids(
        world.org,
        list(peers),
        lambda r: {"status": "conflicted", "conflict_with": [peers[str(r.memory_id)]]},
        namespace=world.dns,
    )
    out = await handle_conflicts_resolve(
        ConflictsResolveInput(
            org=world.org, namespace=world.dns, memory_id=ids[d2], decision="revise", reason="moved"
        )
    )
    assert out.resolved
    await _pass()
    (part,) = await _open_parts(world)
    assert (part["key"], part["change_kind"], part["successor"]) == (
        world.address(d),
        "superseded",
        world.address(d2),
    )


async def test_confirm_then_d2_change_marks_nothing_and_rewrite_follows_d2(
    world: _World,
) -> None:
    """AC4: after AC1, a confirm against D closes its part; a revision of D2 marks nothing
    while S names D only; once S names D2, D2's next revision marks S naming D2."""
    from server.knowledge.api.models_anchors import ConfirmIn, SeenDecision
    from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
    from server.knowledge.app.writes import handle_knowledge_update_metadata

    d = await _decide(world, "Retry delay for failed parts")
    await _write(world, d)
    scenario = "Backoff for failed parts"
    d2 = await _decide(world, scenario, supersedes=[d])
    await _pass()
    assert [p["key"] for p in await _open_parts(world)] == [world.address(d)]
    seen = SeenDecision(namespace=world.dns, key=d, version=await _ordinal(world, d))
    with _person(world):
        await handle_knowledge_update_metadata(
            KnowledgeUpdateMetadataInput(
                org=world.org,
                namespace=world.ns,
                source_uri=S,
                confirm=[ConfirmIn(section="", seen_decision=seen)],
                note="still holds",
            )
        )
    assert await _open_parts(world) == []
    await _decide(world, scenario, outcome="Back off for ten seconds.")
    await _pass()
    assert await _open_parts(world) == []
    await _write(world, d2)
    await _pass()
    assert await _open_parts(world) == []
    await _decide(world, scenario, outcome="Back off for a minute.")
    await _pass()
    (part,) = await _open_parts(world)
    assert (part["key"], part["state"], part["change_kind"]) == (
        world.address(d2),
        "revised",
        "revised",
    )


async def test_changes_that_do_not_mark(world: _World) -> None:
    """AC8: a tag edit, a pin, a verification, the same text recorded again and a proposal
    decided with the same text move no claim or outcome: no pass opens a part."""
    from server.memory.api.models_crud import (
        MemorySetInput,
        MemoryUpdateByIdInput,
        MemoryVerifyInput,
    )
    from server.memory.app.handlers import handle_memory_pin
    from server.memory.app.update import handle_memory_update_by_id
    from server.memory.app.verify import handle_memory_verify

    scenario = "Retry delay for failed parts"
    d = await _decide(world, scenario)
    proposed = await _decide(world, "Backoff for failed parts", stage="proposed")
    await _write(world, d, proposed)
    await _pass()
    row = await _row(world, d)

    async def tags() -> None:
        await handle_memory_update_by_id(
            MemoryUpdateByIdInput(org=world.org, memory_id=row["id"], tags=[*row["tags"], "x"])
        )

    async def pin() -> None:
        fresh = await _row(world, d)
        import json

        await handle_memory_pin(
            MemorySetInput(
                org=world.org,
                namespace=world.dns,
                agent=AGENT,
                memory_key=d,
                memory_type=fresh["memory_type"],
                value=json.loads(fresh["value"]),
                tags=list(fresh["tags"]),
            )
        )

    async def verify() -> None:
        fresh = await _row(world, d)
        assert (
            await handle_memory_verify(
                MemoryVerifyInput(org=world.org, memory_id=fresh["id"], actor="process:you")
            )
        ).found

    async def same_text() -> None:
        assert await _decide(world, scenario) == d

    async def decided() -> None:
        assert await _decide(world, "Backoff for failed parts") == proposed

    for change in (tags, pin, verify, same_text, decided):
        await change()
        await _pass()
        assert await _open_parts(world) == [], change.__name__


async def test_outcome_worked_keeps_the_callout_and_does_not_demote(world: _World) -> None:
    """AC9: a worked outcome opens a part `outcome_recorded` with `worked` true, and the
    mark does not demote the section."""
    from server.memory.api.models_decision import DecisionOutcomeInput
    from server.memory.app.decision import handle_decision_outcome

    d = await _decide(world, "Retry delay for failed parts")
    await _write(world, d)
    await _pass()
    await handle_decision_outcome(
        DecisionOutcomeInput(
            org=world.org,
            namespace=world.dns,
            memory_key=d,
            realized_outcome="No part failed twice.",
            success=True,
        )
    )
    await _pass()
    (part,) = await _open_parts(world)
    assert (part["change_kind"], part["worked"]) == ("outcome_recorded", True)
    (read,) = (await document_marks.open_reads(world.org, [(world.ns, S)]))[(world.ns, S)]
    assert not read.demotes


async def _erase_namespace(org: str, namespace: str) -> None:
    """The saga's steps that delete a namespace's decisions, then its living documents."""
    from server.erasure.app import saga_steps
    from server.erasure.store import steps_graph, steps_memory

    await steps_memory.delete_memory_by_namespace(org, namespace)
    await steps_memory.delete_memory_versions_by_namespace(org, namespace)
    await steps_graph.delete_records_by_namespace(org, namespace)
    await saga_steps._step_delete_living_documents_by_ns(org, namespace)


async def _naming(w: _World, needle: str) -> int:
    """The rows of S, any version, in the mark tables and the link tables whose text
    holds `needle`."""
    from server.core.ch import get_client

    n = 0
    for table, column in (
        ("loom.document_open_marks", "parts"),
        ("loom.document_marks", "parts"),
        ("loom.document_links", "target_namespace"),
    ):
        row = await get_client().query_one(
            f"SELECT count() AS n FROM {table} FINAL WHERE org = {{org:String}}"
            " AND namespace = {ns:String} AND source_uri = {u:String}"
            f" AND position({column}, {{needle:String}}) > 0",
            params={"org": w.org, "ns": w.ns, "u": S, "needle": needle},
        )
        n += int((row or {}).get("n") or 0)
    return n


async def _settle_items(org: str) -> list[dict[str, Any]]:
    import json

    from server.code.app import memory_links as code
    from server.knowledge.app.anchor_reconcile import FOCUS_PREFIX
    from server.knowledge.domain.anchor_check import CURSOR_NS

    items = await code.worker_cursors(f"{FOCUS_PREFIX}{org}/d/", namespace=CURSOR_NS)
    return [json.loads(v) for v in items.values()]


async def test_erasing_ds_namespace_closes_the_part_gone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC13: S rests on D with an open decision part and a closed episode naming D. With
    the anchors worker off, erasing D's namespace leaves no row of S naming it and
    queues S to settle before its writes and again after them; the reconcile then
    closes the part `decision_gone`."""
    from server.knowledge.app.anchor_pass import AnchorPassResult
    from server.settings import settings

    d = await _decide(world, "Retry delay for failed parts")
    e = await _decide(world, "Backoff for failed parts")
    await _write(world, d, e)
    await _decide(world, "Backoff for failed parts", outcome="Back off for ten seconds.")
    await _pass()
    await _write(world, d)  # E's part closes `decision_dropped`: an episode names E
    await _decide(world, "Retry delay for failed parts", outcome="Retry each part twice.")
    await _pass()
    assert [p["key"] for p in await _open_parts(world)] == [world.address(d)]
    assert await _naming(world, f"{world.dns}/") > 0

    monkeypatch.setattr(settings, "code_doc_anchors_enabled", False)
    await _erase_namespace(world.org, world.dns)
    assert await _naming(world, f"{world.dns}/") == 0
    assert await _naming(world, d) == await _naming(world, e) == 0
    items = await _settle_items(world.org)
    assert [(i["docs"], i.get("settle")) for i in items] == [([[world.ns, S]], True)] * 2

    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    result = AnchorPassResult()
    await anchor_reconcile.reconcile(result, until=time.monotonic() + 60)
    assert not result.errors, result.errors
    assert result.decision_parts_closed == 1
    assert await _open_parts(world) == []
    (part,) = [p for p in await _episode_parts(world) if p["how"] == "decision_gone"]
    assert part["key"].startswith(marks.ERASED_KEY)
    assert await _naming(world, f"{world.dns}/") == 0
    assert await _settle_items(world.org) == []


async def test_a_retried_namespace_step_still_settles_its_resting_pages(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace step that fails after its deletes and runs again leaves S queued to
    settle: the first run queued it before any write, and once a merge drops the mark
    versions from before the scrub, the retry finds no link or mark row naming D's
    namespace. The reconcile then closes S's part `decision_gone`."""
    from server.core.ch import get_client
    from server.erasure.app import saga_steps
    from server.erasure.store import steps_living_documents as living_steps
    from server.knowledge.app.anchor_pass import AnchorPassResult
    from server.settings import settings

    d = await _decide(world, "Retry delay for failed parts")
    await _write(world, d)
    await _decide(world, "Retry delay for failed parts", outcome="Retry each part twice.")
    await _pass()
    assert [p["key"] for p in await _open_parts(world)] == [world.address(d)]

    monkeypatch.setattr(settings, "code_doc_anchors_enabled", False)
    scrub_cursors = living_steps.scrub_anchor_cursors

    async def fails_once(*a: Any, **kw: Any) -> None:
        monkeypatch.setattr(living_steps, "scrub_anchor_cursors", scrub_cursors)
        raise RuntimeError("the step fails after its deletes")

    monkeypatch.setattr(living_steps, "scrub_anchor_cursors", fails_once)
    with pytest.raises(RuntimeError, match="after its deletes"):
        await _erase_namespace(world.org, world.dns)
    for table in (document_marks.OPEN, document_marks.EPISODES):
        await get_client().execute(f"OPTIMIZE TABLE {table} FINAL")
    await saga_steps._step_delete_living_documents_by_ns(world.org, world.dns)
    assert await _naming(world, f"{world.dns}/") == 0
    items = await _settle_items(world.org)
    assert [(i["docs"], i.get("settle")) for i in items] == [([[world.ns, S]], True)]

    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)
    result = AnchorPassResult()
    await anchor_reconcile.reconcile(result, until=time.monotonic() + 60)
    assert not result.errors, result.errors
    assert result.decision_parts_closed == 1
    assert await _open_parts(world) == []


async def test_a_chunk_mark_does_not_raise_a_planes_read(world: _World) -> None:
    """A namespace's planes read takes its memory mark and not a later chunk mark."""
    from server.core import namespace_write_marks as W
    from server.core.ch import get_client

    t1 = datetime(2026, 1, 1, 12, 0, 0)
    t2 = t1 + timedelta(minutes=5)
    await get_client().insert(
        W.TABLE,
        [
            {"org": world.org, "namespace": world.ns, "plane": "memory", "last_write": t1},
            {"org": world.org, "namespace": world.ns, "plane": "chunk", "last_write": t2},
        ],
    )
    got = await W.last_writes(world.org, [world.ns], planes=("memory", "record"))
    assert got[world.ns].replace(tzinfo=None) == t1
    every = await W.last_writes(world.org, [world.ns])
    assert every[world.ns].replace(tzinfo=None) == t2
