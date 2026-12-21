"""A publication writes its parts under keys derived from its id, namespace and part
names, then one marker that lists them; readers treat a set without its marker, or with
a part at another revision, as absent.

A fake server behind the Agent's HTTP client stores documents, keeps each answer under
its `Idempotency-Key`, replays a repeated key and body with `X-Idempotent-Replay: true`,
and refuses a repeated key with another body with 409."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import Agent, PartResult, PublicationError, PublicationSet, SyncAgent
from loom.errors import AuthInsufficient, BackendUnavailable, IdempotentConflict
from loom.knowledge import SearchHit, _hit
from loom.ops import OPS
from loom.publication import (
    PARTS_MAX,
    READ_CONCURRENCY,
    body_sha256,
    content_sha256,
    idempotency_key,
)

VECTORS = json.loads(
    (Path(__file__).resolve().parents[2] / "sdk/testdata/publication_vectors.json").read_text(
        encoding="utf-8"
    )
)
KEY = re.compile(r"pub:p1:[0-9a-f]{32}")
# The fields every call carries for the Agent, beside its own.
IDENTITY = {"org", "namespace", "agent", "user_id", "session_id", "run_id"}


class FakeLoom:
    """Documents by (namespace, address), answers by (op, key), and every request seen."""

    def __init__(self) -> None:
        self.docs: dict[tuple[str, str], dict[str, Any]] = {}
        self.answers: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
        self.sent: list[tuple[str, dict[str, Any], str]] = []
        # An address whose write answers this outcome and stores nothing.
        self.outcomes: dict[str, str] = {}
        # An address whose write raises a 503 before storing.
        self.failing: set[str] = set()
        # An address whose read answers 403.
        self.forbidden: set[str] = set()
        # An address whose write waits for the event before it answers, and the event set
        # once such a write arrived.
        self.held: dict[str, asyncio.Event] = {}
        # Once set, every read of an address not in `forbidden` waits for it to clear.
        self.reads_held: asyncio.Event | None = None
        self.arrived = asyncio.Event()

    def ops(self, op: str) -> list[dict[str, Any]]:
        return [body for name, body, _ in self.sent if name == op]

    async def __call__(self, req: httpx.Request) -> httpx.Response:
        op = req.url.path.removeprefix("/v1/")
        body = json.loads(req.content)
        key = req.headers.get("Idempotency-Key", "")
        self.sent.append((op, body, key))
        if op == "knowledge.get":
            if self.reads_held is not None and body["source_uri"] not in self.forbidden:
                await self.reads_held.wait()
            return self._get(body)
        uri = str(body.get("source_uri") or body.get("memory_key") or "")
        if uri in self.held:
            self.arrived.set()
            await self.held[uri].wait()
        if uri in self.failing:
            return httpx.Response(503, json={"detail": {"code": "BACKEND_UNAVAILABLE"}})
        digest = json.dumps(body, sort_keys=True)
        if key and (op, key) in self.answers:
            seen, answer = self.answers[(op, key)]
            if seen != digest:
                return httpx.Response(409, json={"detail": {"code": "IDEMPOTENT_CONFLICT"}})
            return httpx.Response(200, json=answer, headers={"X-Idempotent-Replay": "true"})
        answer = self._add(body) if op.startswith("knowledge.") else {"version": 1}
        if key:
            self.answers[(op, key)] = (digest, answer)
        return httpx.Response(200, json=answer)

    def _add(self, body: dict[str, Any]) -> dict[str, Any]:
        uri, ns = body["source_uri"], body.get("namespace", "")
        if uri in self.outcomes:
            return {"outcome": self.outcomes[uri], "doc_id": "", "revision": None}
        doc = self.docs.get((ns, uri))
        if doc is not None and doc["content"] == body["content"]:
            return {"outcome": "unchanged", "doc_id": doc["doc_id"], "revision": doc["revision"]}
        revision = doc["revision"] + 1 if doc else 1
        doc = {**body, "doc_id": f"d-{uri}", "revision": revision}
        self.docs[(ns, uri)] = doc
        return {"outcome": "published", "doc_id": doc["doc_id"], "revision": revision}

    def _get(self, body: dict[str, Any]) -> httpx.Response:
        uri, ns = body["source_uri"], body.get("namespace", "")
        if uri in self.forbidden:
            return httpx.Response(403, json={"detail": {"code": "AUTH_INSUFFICIENT"}})
        doc = self.docs.get((ns, uri))
        if doc is None:
            return httpx.Response(200, json={"found": False, "source_uri": uri})
        return httpx.Response(
            200,
            json={
                "found": True,
                "source_uri": uri,
                "revision": doc["revision"],
                "metadata": doc.get("metadata") or {},
                "tags": doc.get("tags") or [],
            },
        )


async def _agent(fake: FakeLoom, namespace: str = "docs", **options: Any) -> Agent:
    agent = Agent(
        "acme",
        namespace,
        "writer",
        base_url="http://x",
        api_key="k",
        coalesce_sets=False,
        **options,
    )
    await agent.transport._client.aclose()
    agent.transport._client = httpx.AsyncClient(
        base_url="http://x", transport=httpx.MockTransport(fake)
    )
    return agent


async def _published(fake: FakeLoom, agent: Agent) -> None:
    async with agent.publication("p1") as pub:
        await pub.add("guide/a", "alpha")
        await pub.add("guide/b", "beta")


# ---- keys and digests ----------------------------------------------------


@pytest.mark.parametrize("v", VECTORS["keys"], ids=lambda v: v["name"])
def test_the_key_of_each_write_is_the_vectors_key(v: dict[str, Any]) -> None:
    assert idempotency_key(v["kind"], v["publication_id"], v["namespace"], v["part"]) == v["key"]


@pytest.mark.parametrize("v", VECTORS["contents"], ids=lambda v: v["name"])
def test_a_document_digest_is_the_vectors_digest(v: dict[str, Any]) -> None:
    assert content_sha256(v["content"]) == v["sha256"]


@pytest.mark.parametrize("v", VECTORS["bodies"], ids=lambda v: v["name"])
def test_a_body_digest_is_the_vectors_digest(v: dict[str, Any]) -> None:
    assert body_sha256(v["body"]) == v["sha256"]


# ---- writing -------------------------------------------------------------


async def test_add_sends_the_key_the_tag_once_and_the_agents_identity() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        pub = agent.publication("p1")
        got = await pub.add("guide/a", "alpha", tags=["guide", "publication:p1"], title="A")
        op, body, key = fake.sent[0]
        assert op == "knowledge.add" and KEY.fullmatch(key)
        assert key == idempotency_key("part", "p1", "docs", "guide/a")
        assert body["tags"] == ["guide", "publication:p1"]
        assert (body["org"], body["namespace"], body["agent"]) == ("acme", "docs", "writer")
        assert (body["title"], body["content"], body["session_id"]) == ("A", "alpha", "-")
        assert got == PartResult(
            part="guide/a",
            op="knowledge.add",
            sha256=content_sha256("alpha"),
            source_uri="guide/a",
            doc_id="d-guide/a",
            revision=1,
        )
    finally:
        await agent.close()


async def test_adding_a_part_again_sends_the_same_key_and_the_server_replays_it() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        first = await agent.publication("p1").add("guide/a", "alpha", part="intro")
        again = await agent.publication("p1").add("guide/a", "alpha", part="intro")
        assert fake.sent[0][2] == fake.sent[1][2] == idempotency_key("part", "p1", "docs", "intro")
        assert again.replayed and not first.replayed
        assert (again.doc_id, again.revision) == (first.doc_id, first.revision)
        assert fake.docs[("docs", "guide/a")]["revision"] == 1
    finally:
        await agent.close()


async def test_a_part_sent_again_with_another_body_raises_the_conflict() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        await agent.publication("p1").add("guide/a", "alpha")
        with pytest.raises(IdempotentConflict):
            await agent.publication("p1").add("guide/a", "alpha, edited")
    finally:
        await agent.close()


async def test_complete_writes_the_marker_last_with_the_manifest_sorted_by_part() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        pub = agent.publication("p1")
        await pub.add("guide/b", "beta")
        await pub.write("memory.set", {"memory_key": "release", "value": "v3"}, part="a-memory")
        await pub.add("guide/a", "alpha")
        done = await pub.complete()
        op, marker, key = fake.sent[-1]
        assert op == "knowledge.add" and key == idempotency_key("marker", "p1", "docs", "")
        assert marker["source_uri"] == "publication/p1" == done.marker_uri
        assert marker["title"] == "Publication p1"
        assert marker["content"] == "Publication p1 is complete: 3 parts."
        assert marker["tags"] == ["publication:p1"]
        manifest = marker["metadata"]["publication"]
        assert (manifest["publication"], manifest["id"], manifest["namespace"]) == (1, "p1", "docs")
        assert [e["part"] for e in manifest["parts"]] == ["a-memory", "guide/a", "guide/b"]
        assert manifest["parts"][0] == {
            "part": "a-memory",
            "op": "memory.set",
            "sha256": body_sha256({"memory_key": "release", "value": "v3"}),
        }
        assert manifest["parts"][1] == {
            "part": "guide/a",
            "op": "knowledge.add",
            "sha256": content_sha256("alpha"),
            "source_uri": "guide/a",
            "doc_id": "d-guide/a",
            "revision": 1,
        }
        assert [p.part for p in done.parts] == ["a-memory", "guide/a", "guide/b"]
        assert done.parts[0] == PartResult(
            "a-memory", "memory.set", body_sha256({"memory_key": "release", "value": "v3"})
        )
        assert (done.revision, done.replayed) == (1, False)
        assert await pub.complete() is done and len(fake.ops("knowledge.add")) == 3
    finally:
        await agent.close()


async def test_parts_and_marker_go_to_the_namespace_and_address_it_is_given() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        pub = agent.publication("p1", namespace="shared", marker_uri="sets/p1")
        await pub.add("guide/a", "alpha")
        done = await pub.complete()
        assert [body["namespace"] for _, body, _ in fake.sent] == ["shared", "shared"]
        assert fake.sent[-1][2] == idempotency_key("marker", "p1", "shared", "")
        assert done == PublicationSet("p1", "shared", "sets/p1", 1, done.parts)
        assert ("shared", "sets/p1") in fake.docs and ("docs", "sets/p1") not in fake.docs
        got = await agent.publication("p1", namespace="shared", marker_uri="sets/p1").read()
        assert got is not None and [p.part for p in got.parts] == ["guide/a"]
        assert await agent.publication("p1").read() is None
    finally:
        await agent.close()


async def test_misuse_is_refused_before_anything_is_sent() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        with pytest.raises(ValueError, match="publication_id"):
            agent.publication("A b")
        pub = agent.publication("p1")
        with pytest.raises(ValueError, match="after its parts"):
            await pub.complete()
        with pytest.raises(ValueError, match="idempotent write op"):
            await pub.write("knowledge.search", {"query": "q"}, part="read")
        with pytest.raises(ValueError, match="idempotent write op"):
            await pub.write("assistant.ask", {"question": "q"}, part="ask")
        # Idempotent and not read-only, but the server keeps no answer of a keyed call, so
        # a resend of the part would run again instead of replaying.
        for no_replay in ("org.create", "knowledge.source.worker_resources"):
            assert OPS[no_replay].idempotent and not OPS[no_replay].read_only
            with pytest.raises(ValueError, match="the server replays"):
                await pub.write(no_replay, {"name": "n"}, part=no_replay)
        with pytest.raises(ValueError, match="1 to 512"):
            await pub.add("guide/a", "alpha", part="")
        with pytest.raises(ValueError, match="1 to 512"):
            await pub.add("guide/a", "alpha", part="\U0001d11e" * 513)
        with pytest.raises(ValueError, match="list of strings"):
            await pub.add("guide/a", "alpha", tags="guide")
        assert fake.sent == []
        for i in range(PARTS_MAX):
            await pub.write("memory.set", {"memory_key": f"k{i}", "value": i}, part=f"k{i}")
        sent = len(fake.sent)
        with pytest.raises(ValueError, match="at most 256"):
            await pub.write("memory.set", {"memory_key": "k", "value": 0}, part="one-more")
        await pub.write("memory.set", {"memory_key": "k0", "value": 0}, part="k0")
        await pub.complete()
        with pytest.raises(ValueError, match="new id"):
            await pub.add("guide/z", "zeta")
        assert len(fake.sent) == sent + 2
        # A name is counted in code points, as the TypeScript SDK counts it.
        astral = "\U0001d11e" * 512
        assert (await agent.publication("p2").add("guide/y", "psi", part=astral)).part == astral
    finally:
        await agent.close()


async def test_a_part_the_agent_would_stamp_with_its_run_names_the_run() -> None:
    """Fails when a memory-plane part written inside a run goes out with the run's id the
    Agent adds, which a re-run under another run would send otherwise, so its resend
    would conflict."""
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        async with agent.run.scope(goal="publish", run_id="r1"):
            pub = agent.publication("p1")
            with pytest.raises(ValueError, match="name run_id"):
                await pub.write("memory.set", {"memory_key": "k", "value": 1}, part="k")
            assert fake.ops("memory.set") == []
            await pub.write("memory.set", {"memory_key": "k", "value": 1, "run_id": "r1"}, part="k")
            await pub.add("guide/a", "alpha")  # a document write takes no run
            await pub.complete()
        assert [b["run_id"] for b in fake.ops("memory.set")] == ["r1"]
        assert {b["run_id"] for b in fake.ops("knowledge.add")} == {"-"}
    finally:
        await agent.close()
    ambient = await _agent(fake, auto_run=True)
    try:
        with pytest.raises(ValueError, match="name run_id"):
            await ambient.publication("p2").write(
                "memory.set", {"memory_key": "k", "value": 1}, part="k"
            )
        assert len(fake.ops("memory.set")) == 1
    finally:
        await ambient.close()


async def test_complete_refuses_while_a_part_is_in_flight() -> None:
    fake = FakeLoom()
    fake.held["guide/a"] = asyncio.Event()
    agent = await _agent(fake)
    try:
        pub = agent.publication("p1")
        writing = asyncio.ensure_future(pub.add("guide/a", "alpha"))
        await fake.arrived.wait()
        with pytest.raises(ValueError, match="in flight"):
            await pub.complete()
        fake.held["guide/a"].set()
        await writing
        assert (await pub.complete()).parts[0].part == "guide/a"
    finally:
        await agent.close()


async def test_a_part_that_raised_blocks_complete_until_it_is_written_again() -> None:
    fake = FakeLoom()
    fake.failing.add("guide/b")
    agent = await _agent(fake)
    try:
        pub = agent.publication("p1", retry={"max_attempts": 1})
        await pub.add("guide/a", "alpha")
        with pytest.raises(BackendUnavailable):
            await pub.add("guide/b", "beta")
        with pytest.raises(PublicationError) as raised:
            await pub.complete()
        assert (raised.value.part, raised.value.outcome) == ("guide/b", "failed")
        assert raised.value.category == "input" and not raised.value.retryable
        fake.failing.clear()
        await pub.add("guide/b", "beta")
        assert [p.part for p in (await pub.complete()).parts] == ["guide/a", "guide/b"]
    finally:
        await agent.close()


@pytest.mark.parametrize("outcome", ["draft", "conflict"])
async def test_a_part_held_as_a_draft_or_refused_raises_naming_the_outcome(outcome: str) -> None:
    fake = FakeLoom()
    fake.outcomes["guide/a"] = outcome
    agent = await _agent(fake)
    try:
        pub = agent.publication("p1")
        with pytest.raises(PublicationError) as raised:
            await pub.add("guide/a", "alpha")
        assert (raised.value.part, raised.value.outcome) == ("guide/a", outcome)
        with pytest.raises(PublicationError) as raised:
            await pub.complete()
        assert (raised.value.part, raised.value.outcome) == ("guide/a", outcome)
        assert len(fake.sent) == 1
    finally:
        await agent.close()


async def test_a_second_part_or_the_marker_at_one_address_is_refused() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        pub = agent.publication("p1")
        await pub.add("guide/a", "alpha", part="intro")
        await pub.add("guide/a", "alpha", part="intro")
        with pytest.raises(ValueError, match="another part"):
            await pub.add("guide/a", "alpha, again", part="setup")
        upsert = {"source_uri": "guide/a", "content": "alpha"}
        with pytest.raises(ValueError, match="another part"):
            await pub.write("knowledge.upsert", upsert, part="other")
        with pytest.raises(ValueError, match="marker address"):
            await pub.add("publication/p1", "beta")
        assert len(fake.sent) == 2
        assert [p.part for p in (await pub.complete()).parts] == ["intro"]
        elsewhere = agent.publication("p2", marker_uri="sets/p2")
        assert (await elsewhere.add("publication/p2", "beta")).revision == 1
    finally:
        await agent.close()


async def test_a_clean_block_writes_the_marker_and_an_exception_writes_none() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        with pytest.raises(RuntimeError, match="stop"):
            async with agent.publication("p2") as pub:
                await pub.add("guide/a", "alpha")
                raise RuntimeError("stop")
        assert ("docs", "publication/p2") not in fake.docs
        await _published(fake, agent)
        assert fake.sent[-1][1]["source_uri"] == "publication/p1"
    finally:
        await agent.close()


# ---- reading -------------------------------------------------------------


async def test_read_answers_the_set_only_while_its_marker_and_revisions_hold() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        assert await agent.publication("p1").read() is None
        await _published(fake, agent)
        got = await agent.publication("p1").read()
        assert got is not None and [p.part for p in got.parts] == ["guide/a", "guide/b"]
        assert [p.revision for p in got.parts] == [1, 1] and got.revision == 1
        assert set(fake.ops("knowledge.get")[-1]) <= {"source_uri", *IDENTITY}
        fake.docs[("docs", "guide/b")]["revision"] = 2
        assert await agent.publication("p1").read() is None
        del fake.docs[("docs", "guide/b")]
        assert await agent.publication("p1").read() is None
    finally:
        await agent.close()


@pytest.mark.parametrize(
    "change",
    [{"id": "p9"}, {"publication": 2}, {"publication": True}, {"parts": "guide/a"}],
    ids=["another-id", "version-2", "version-true", "parts-not-a-list"],
)
async def test_read_answers_none_for_a_manifest_it_does_not_read(change: dict[str, Any]) -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        await _published(fake, agent)
        fake.docs[("docs", "publication/p1")]["metadata"]["publication"].update(change)
        assert await agent.publication("p1").read() is None
    finally:
        await agent.close()


async def test_a_refused_marker_read_raises_rather_than_answering_absent() -> None:
    fake = FakeLoom()
    fake.forbidden.add("publication/p1")
    agent = await _agent(fake)
    try:
        with pytest.raises(AuthInsufficient):
            await agent.publication("p1").read()
    finally:
        await agent.close()


async def test_published_only_keeps_what_a_marker_holds() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        tag = ["publication:p1"]
        hits: list[Any] = [
            {"source_uri": "guide/a", "tags": tag, "revision": 1},
            {"source_uri": "notes", "tags": ["other"]},
            {"source_uri": "odd", "tags": ["publication:Bad Id"]},
        ]
        assert await agent.published_only(hits) == hits[1:]
        await _published(fake, agent)
        objects = [
            _hit(_wire("guide/b", tag, revision=1)),
            _hit(_wire("guide/a", tag, revision=2)),
            _hit(_wire("publication/p1", tag)),
            _hit(_wire("guide/a", tag)),
        ]
        kept = await agent.published_only([*hits, *objects])
        assert kept == [hits[0], hits[1], hits[2], objects[0], objects[2], objects[3]]
        assert all(a is b for a, b in zip(kept[3:], [objects[0], *objects[2:]], strict=True))
        assert len(fake.ops("knowledge.get")) == 2  # one marker read per call
    finally:
        await agent.close()


async def test_a_failed_read_starts_no_other_read() -> None:
    fake = FakeLoom()
    fake.forbidden.add("publication/p00")
    fake.reads_held = asyncio.Event()
    agent = await _agent(fake)
    try:
        hits = [{"source_uri": f"guide/{i}", "tags": [f"publication:p{i:02}"]} for i in range(20)]
        with pytest.raises(AuthInsufficient):
            await agent.published_only(hits)
        fake.reads_held.set()
        await asyncio.sleep(0.05)  # what a read left running would send by now
        assert 1 <= len(fake.ops("knowledge.get")) <= READ_CONCURRENCY
    finally:
        await agent.close()


async def test_published_only_reads_one_marker_per_namespace_and_id() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        hits = [
            {"source_uri": "a", "tags": ["publication:p1", "publication:p2"]},
            {"source_uri": "b", "tags": ["publication:p1"], "namespace": "other"},
            {"source_uri": "c", "tags": ["publication:p1"]},
        ]
        assert await agent.published_only(hits) == []
        read = sorted((b["namespace"], b["source_uri"]) for b in fake.ops("knowledge.get"))
        assert read == [("docs", "publication/p1"), ("docs", "publication/p2")] + [
            ("other", "publication/p1")
        ]
    finally:
        await agent.close()


def _wire(uri: str, tags: list[str], revision: int | None = None) -> dict[str, Any]:
    hit: dict[str, Any] = {
        "source_uri": uri,
        "chunk_idx": 0,
        "content": "text",
        "tags": tags,
        "distance": 0.1,
        "similarity": 0.9,
    }
    if revision is not None:
        hit["revision"] = revision
    return hit


# ---- the transport and the hit fields -----------------------------------


async def test_a_call_result_is_replayed_only_with_the_header() -> None:
    fake = FakeLoom()
    agent = await _agent(fake)
    try:
        body = {"memory_key": "k", "value": "v"}
        first = await agent.call_with_meta("memory.set", body, idempotency_key="k1")
        again = await agent.call_with_meta("memory.set", body, idempotency_key="k1")
        assert (first.replayed, again.replayed) == (False, True)
    finally:
        await agent.close()


def test_a_search_hit_carries_its_revision_and_zero_without_one() -> None:
    assert _hit(_wire("a", [], revision=3)).revision == 3
    assert _hit(_wire("a", [])).revision == 0
    assert SearchHit("a", 0, "", [], 0.0, 1.0).revision == 0


def test_a_sync_agent_publication_blocks_and_completes_on_exit() -> None:
    fake = FakeLoom()
    with SyncAgent("acme", "docs", "writer", base_url="http://x", api_key="k") as sa:
        sa._run(sa.transport._client.aclose())
        sa.transport._client = httpx.AsyncClient(
            base_url="http://x", transport=httpx.MockTransport(fake)
        )
        with sa.publication("p1") as pub:
            part = pub.add("guide/a", "alpha")
            assert part.revision == 1
        assert sa.publication("p1").read() is not None
        hits = [{"source_uri": "guide/a", "tags": ["publication:p1"], "revision": 1}]
        assert sa.published_only(hits) == hits
