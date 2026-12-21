"""A job whose call for one identity is held skips that identity's work, it does not
stall on it: the next selections leave the held work out (or read more and drop
it), so the batch goes to other identities' work while the hold lasts, and the
held work comes back once it is over. A group whose identity cannot be read is
held alone: the other groups' vectors are kept."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core.errors import ModelCallRefused
from server.llm import customer, identity
from server.llm.identity import IdentityUnread
from server.settings import settings
from server.workers import holds
from tests.unit.clock_fake import ManualClock
from tests.unit.switch_state import switch_off
from tests.unit.test_code_embed_credentials import (
    _gemini_bad_key,
    _gemini_compatible_bad_key,
    _status,
)

_REFUSED = {"gateway_status": 429, "gateway_code": "budget_exceeded"}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    c = ManualClock(t=1000.0)
    monkeypatch.setattr(holds.time, "monotonic", c.monotonic)
    monkeypatch.setattr(
        "server.memory.workers.embedding.utc_now",
        lambda: datetime(2026, 10, 1, tzinfo=UTC) + timedelta(seconds=c.t),
    )
    return c


@pytest.fixture
def agents(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Identity headers naming the agent, at gateway.example; no customer header."""
    monkeypatch.setattr(settings, "inference_identity_headers_json", '{"X-Agent": "{agent}"}')
    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    monkeypatch.setattr(settings, "inference_customer_header", "")
    identity._reset_for_tests()
    switch_off()
    yield
    identity._reset_for_tests()


def _stub(key: str, *, created: int, version: int, agent: str = "") -> dict[str, Any]:
    row = memory_repo.build_embedding_row(
        org="acme",
        namespace="shared",
        agent=agent if agent else f"agent-{key[0]}",  # each writer under its own label
        memory_key=key,
        content_excerpt=f"text of {key}",
        embedding_model="m",
        embedding_dim=0,
        embed_attempts=0,
    )
    base = datetime(2026, 10, 1, tzinfo=UTC)
    return {**row, "created_at": base + timedelta(minutes=created), "version": version}


class _Stubs:
    """Candidate selection excludes held stubs before applying the batch limit."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.embedded: set[str] = set()

    async def find(self, *, batch_size: int, **_: Any) -> Any:
        from server.memory.workers.embedding import utc_now

        live = [
            r
            for r in self.rows
            if r["memory_key"] not in self.embedded
            and (r.get("embed_retry_at") is None or r["embed_retry_at"] <= utc_now())
        ]
        candidates = sorted(live, key=lambda r: -r["version"])[: batch_size * 4]
        return [dict(r) for r in sorted(candidates, key=lambda r: r["created_at"])[:batch_size]]

    async def insert(self, rows: list[dict[str, Any]], **_: Any) -> list[dict[str, Any]]:
        self.embedded.update(r["memory_key"] for r in rows if r["embedding_dim"] > 0)
        for row in rows:
            self.rows = [
                dict(row) if old["memory_key"] == row["memory_key"] else old for old in self.rows
            ]
        return rows

    async def writers(self, org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        # a* were written by agent-a, b* by agent-b, into the shared namespace
        by_key = {(r["namespace"], r["memory_key"]): r for r in self.rows}
        return {
            (ns, key): [
                {
                    "agent": by_key[(ns, key)]["agent"],
                    "user_id": "-",
                    "session_id": "-",
                    "actor": f"process:sa:t:agent-{key[0]}",
                }
            ]
            for ns, key in keys
        }


class _Embedder:
    """The gateway's answer by the agent a call names: agent-a is over its budget."""

    model_name, dim = "m", 2

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        agent = customer.headers(await customer.require()).get("X-Agent", "")
        self.calls.append((agent, len(texts)))
        if agent == "agent-a":
            raise ModelCallRefused("refused", hold_s=600.0, **_REFUSED)
        return [[1.0, 0.0] for _ in texts]


def _worker(monkeypatch: pytest.MonkeyPatch, store: _Stubs, embedder: _Embedder) -> Any:
    from server.memory.workers import embedding as w

    async def nothing(*a: Any, **k: Any) -> Any:
        return None

    async def none(*a: Any, **k: Any) -> list[Any]:
        return []

    async def served(rows: list[dict[str, Any]], *a: Any) -> tuple[list[Any], list[Any]]:
        return rows, []

    monkeypatch.setattr(w, "get_embedder", lambda: embedder)
    monkeypatch.setattr(memory_repo, "find_memories_without_embedding_rows", none)
    monkeypatch.setattr(memory_repo, "find_embedding_stubs", store.find)
    monkeypatch.setattr(memory_repo, "insert_embedding_rows", store.insert)
    monkeypatch.setattr(memory_repo, "actors_by_key", store.writers)
    monkeypatch.setattr(memory_repo, "retire_copies_under_unembedded_heads", nothing)
    monkeypatch.setattr(memory_repo, "index_late_rows", nothing)
    monkeypatch.setattr(w, "_stubs_still_served", served)
    monkeypatch.setattr(w, "_refresh_entities", nothing)

    def run(batch: int) -> Any:
        switch_off()
        return asyncio.run(w.run_pass(w.EmbeddingWorkerConfig(batch_size=batch)))

    return run


def test_the_embedding_worker_takes_other_identities_stubs_while_one_is_held(
    agents, clock, monkeypatch
) -> None:
    # agent-a's three stubs are the oldest; the batch holds two.
    store = _Stubs(
        [
            _stub("a1", created=1, version=10),
            _stub("a2", created=2, version=11),
            _stub("a3", created=3, version=12),
            _stub("b1", created=4, version=13),
            _stub("b2", created=5, version=14),
        ]
    )
    embedder = _Embedder()
    run = _worker(monkeypatch, store, embedder)
    first = run(2)
    assert embedder.calls == [("agent-a", 2)] and first.embedded_count == 0
    second = run(2)
    assert embedder.calls[1:] == [("agent-b", 1)]
    run(2)
    assert embedder.calls[1:] == [("agent-b", 1), ("agent-b", 1)]
    assert sorted(store.embedded) == ["b1", "b2"] and second.failed_count == 0
    assert run(2).embedded_count == 0 and len(embedder.calls) == 3
    clock.advance(600)
    run(2)  # the hold is over: agent-a's oldest are asked for again
    assert embedder.calls[3:] == [("agent-a", 2)]


def test_a_held_writers_neighbour_in_its_group_is_embedded_when_the_batch_has_room(
    agents, clock, monkeypatch
) -> None:
    # agent-b writes under agent-a's label: one group, read last with agent-a's stubs
    store = _Stubs(
        [
            _stub("a1", created=1, version=10),
            _stub("a2", created=2, version=11),
            _stub("b1", created=3, version=12, agent="agent-a"),
        ]
    )
    embedder = _Embedder()
    run = _worker(monkeypatch, store, embedder)
    run(2)
    assert embedder.calls == [("agent-a", 2)]
    run(3)  # agent-a's rows are left uncalled, its neighbour's embedded
    assert embedder.calls[1:] == [("agent-b", 1)] and store.embedded == {"b1"}


class _Identities:
    """The profile fold's selection as ClickHouse answers it: the identities not
    left out (switched off, held), the most facts first, at most `lim`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sent: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> Any:
        params = params or {}
        self.sent.append(params)
        held = {tuple(h) for h in params.get("held", [])}
        assert ("held" in params) == ("NOT IN {held:Array(Tuple(String, String, String))}" in sql)
        live = [
            r
            for r in self.rows
            if r["org"] not in set(params.get("off", []))
            and (r["org"], r["namespace"], r["user_id"]) not in held
        ]
        return sorted(live, key=lambda r: -r["n"])[: params["lim"]]


def test_the_profile_fold_gives_a_held_identitys_slot_to_the_next(clock, monkeypatch) -> None:
    from server.memory.workers import profile_consolidation as w

    ch = _Identities(
        [
            {"org": "acme", "namespace": "n", "user_id": "u-big", "n": 9, "writer": ""},
            {"org": "acme", "namespace": "n", "user_id": "u-small", "n": 3, "writer": ""},
        ]
    )
    folded: list[str] = []

    async def fold(ch: Any, row: dict[str, Any], cfg: Any) -> bool:
        folded.append(row["user_id"])
        if row["user_id"] == "u-big":
            raise ModelCallRefused("refused", hold_s=600.0, **_REFUSED)
        return True

    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    monkeypatch.setattr(w, "_consolidate_identity", fold)

    def run() -> Any:
        switch_off()
        return asyncio.run(w.run_pass(w.ProfileConsolidationConfig(max_identities_per_pass=1)))

    first = run()  # one slot: the held identity gives it to the next one read
    assert (first.errors, first.profiles_written) == (0, 1)
    assert folded == ["u-big", "u-small"] and ch.sent[0]["lim"] == 4  # read 4x the slots
    assert run().profiles_written == 1 and folded[2:] == ["u-small"]
    assert ch.sent[1]["held"] == [("acme", "n", "u-big")]  # left out while it is held
    clock.advance(600)
    run()
    assert folded[3] == "u-big" and "held" not in ch.sent[-1]  # the hold is over


class _ByOrg:
    """An embedder whose call for acme cannot name its identity (`IdentityUnread`)."""

    model_name, dim = "m", 2

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if customer.current() == "acme":
            raise IdentityUnread("the identity headers could not read namespace acme/n")
        return [[0.5, 0.5] for _ in texts]

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_many([text]))[0]


@pytest.fixture
def by_org(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """An identity header naming the org: each org's rows are their own call."""
    monkeypatch.setattr(settings, "inference_identity_headers_json", '{"X-Org": "{org}"}')
    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    monkeypatch.setattr(settings, "inference_customer_header", "")
    switch_off()
    yield


async def test_the_embedding_worker_holds_only_the_group_it_cannot_name(by_org) -> None:
    from server.memory.workers import embedding as w

    rows = [
        {"org": "acme", "namespace": "n", "memory_key": "k1", "content_excerpt": "a"},
        {"org": "beta", "namespace": "n", "memory_key": "k2", "content_excerpt": "b"},
    ]
    rows = [{**r, "agent": "a", "user_id": "-"} for r in rows]
    out = await w._embed_rows(_ByOrg(), rows)
    assert out == [(None, w.HELD), ([0.5, 0.5], "")]  # beta's vector is kept
    assert rows[0]["embed_retry_at"] > w.utc_now()
    assert "embed_retry_at" not in rows[1]


class _RefusesAcme:
    """An embedder the provider answers `refusal()` for acme's calls."""

    model_name, dim = "text-embedding-3-small", 2

    def __init__(self, refusal: Callable[[], Exception]) -> None:
        self.refusal, self.acme_calls = refusal, 0

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        if customer.current() == "acme":
            self.acme_calls += 1
            raise self.refusal()
        return [[0.5, 0.5] for _ in texts]


def _two_orgs() -> list[dict[str, Any]]:
    rows = [("acme", "k1"), ("acme", "k2"), ("acme", "k3"), ("beta", "k4")]
    return [
        {
            "org": o,
            "namespace": "n",
            "memory_key": k,
            "content_excerpt": k,
            "agent": "a",
            "user_id": "-",
        }
        for o, k in rows
    ]


@pytest.mark.parametrize(
    ("refusal", "noted"),
    [
        (lambda: _status(401), "HTTP 401 invalid_api_key"),
        (_gemini_bad_key, "HTTP 400 API_KEY_INVALID"),
        (_gemini_compatible_bad_key, "HTTP 400 API_KEY_INVALID"),
    ],
)
async def test_a_refused_key_holds_its_rows_with_one_call_and_no_attempt(
    by_org, refusal, noted
) -> None:
    from server.memory.workers import embedding as w
    from server.workers import pass_context

    embedder, rows = _RefusesAcme(refusal), _two_orgs()
    with pass_context.ensure_pass("embedding_worker") as ctx:
        out = await w._embed_rows(embedder, rows)
    assert out == [(None, w.HELD)] * 3 + [([0.5, 0.5], "")]  # beta's vector is kept
    assert embedder.acme_calls == 1  # no per-row call after the batch's refusal
    assert ctx.first() == ("embed:acme", "CredentialsRefused", noted)  # never the message
    wait = timedelta(seconds=settings.inference_refusal_cooldown_seconds)
    assert rows[0]["embed_retry_at"] > w.utc_now() + wait - timedelta(minutes=1)


async def test_a_403_is_each_rows_failure_stored_without_the_message(by_org) -> None:
    from server.memory.workers import embedding as w

    embedder, rows = _RefusesAcme(lambda: _status(403)), _two_orgs()
    out = await w._embed_rows(embedder, rows)
    assert out == [(None, "HTTP 403 invalid_api_key")] * 3 + [([0.5, 0.5], "")]
    assert embedder.acme_calls == 4  # the batch, then each row
    assert "embed_retry_at" not in rows[0]


def test_code_recovery_holds_only_the_group_it_cannot_name(by_org) -> None:
    from server.code.workers import embed_recovery as w

    class _Repo:
        rows: list[Any] = []

        def tombstone_of(self, table: str, live: dict[str, Any]) -> dict[str, Any]:
            return dict(live)

        async def insert_rows(self, table: str, rows: list[Any]) -> None:
            self.rows = self.rows + list(rows)

    repo = _Repo()
    rows = [
        {"org": org, "namespace": f"code-{org}", "text": "def f(): pass", "embed_attempts": 4}
        for org in ("acme", "beta")
    ]
    result = w.CodeEmbedRecoveryResult()
    embedded, _ = asyncio.run(
        w._embed_rows(
            repo,
            "code_chunks",
            rows,
            _ByOrg(),
            text_of=lambda r: r["text"],
            max_attempts=5,
            result=result,
            calls=w.OrgCalls(),
            refused=[],
        )
    )
    assert embedded == 1 and result.failed == 0 and result.switched_off == 1
    assert [r["org"] for r in repo.rows] == ["beta"]


def test_reembed_writes_the_groups_it_could_name(by_org) -> None:
    from server.memory.app import reembed

    table = "conversation_embeddings"
    text = reembed._TABLES[table]["text"]

    class _CH:
        rows: list[Any] = []

        async def insert(self, table: str, rows: list[Any], **_: Any) -> None:
            self.rows = rows

    ch = _CH()
    chunk = [{"org": "acme", text: "a"}, {"org": "beta", text: "b"}]
    left = asyncio.run(reembed._rewrite_page(ch, _ByOrg(), table, chunk, key_only=False))
    assert left == {"acme": 1} and [r["org"] for r in ch.rows] == ["beta"]


@pytest.fixture
def rebuild_seams(monkeypatch: pytest.MonkeyPatch) -> Any:
    """`provider_rebuild_batch`, embedding each row's `content` into `embedding`, a row's
    target row being the row with no vector."""
    from server.insights.app import provider_rebuild_batch as batch

    monkeypatch.setattr(
        batch,
        "_inputs",
        lambda table, rows, source, _held: (
            [r["content"] for r in rows],
            [(i, "embedding") for i in range(len(rows))],
        ),
    )
    monkeypatch.setattr(
        batch, "_empty_target_row", lambda t, row, m: {**row, "embedding": [], "embedding_dim": 0}
    )
    return batch


def test_a_rebuild_stages_the_group_it_cannot_name_without_a_vector(by_org, rebuild_seams) -> None:
    rows = [{"org": "acme", "content": "a"}, {"org": "beta", "content": "b"}]
    out = asyncio.run(rebuild_seams.rebuild_batch("memory_embeddings", rows, _ByOrg()))
    assert out.rows_waiting == 1
    assert out.retry_after_s == 30.0
    assert (out.rows[1]["embedding"], out.rows[1]["embedding_dim"]) == ([0.5, 0.5], 2)


@pytest.fixture
def plain_http_embedder(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Any, list[Any]]]:
    """The configured embedder, keyless at a plain-HTTP host, on the model client, whose
    wire keeps each request and answers one vector per text; no identity header reads the
    namespace, and `secret` is restricted in acme."""
    import httpx

    from server.auth import directory as directory_mod
    from server.clients import _http
    from server.embedding import compatible
    from tests.unit.posture_world import RestrictedDirectory

    sent: list[Any] = []

    def wire(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        texts = json.loads(request.content)["input"]
        data = [{"index": i, "embedding": [0.5, 0.5]} for i in range(len(texts))]
        return httpx.Response(200, json={"data": data})

    client = _http._build(
        transport=httpx.MockTransport(wire), event_hooks={"request": [_http._on_request]}
    )
    monkeypatch.setattr(compatible, "get_model_client", lambda: client)
    monkeypatch.setattr(settings, "inference_identity_headers_json", "")
    monkeypatch.setattr(settings, "inference_customer_header", "")
    monkeypatch.setattr(settings, "embedding_base_url", "http://emb.internal:8080/v1")
    switch_off()
    kept = directory_mod._directory
    directory_mod.use_directory(RestrictedDirectory(frozenset({"secret"})))  # type: ignore[arg-type]
    embedder = compatible.CompatibleEmbedder(
        model="m", dim=2, api_key="", base_url=settings.embedding_base_url
    )
    yield embedder, sent
    directory_mod.use_directory(kept)


async def test_a_restricted_namespace_is_held_from_a_plain_http_embedder_with_no_attempt(
    plain_http_embedder, monkeypatch
) -> None:
    """With no identity header reading the namespace, an org's rows still go in one call
    per namespace: the restricted one is held, the org's others are embedded."""
    from server.llm import endpoint_posture
    from server.memory.workers import embedding as w

    embedder, sent = plain_http_embedder
    rows = [
        {"org": "acme", "namespace": ns, "memory_key": ns, "content_excerpt": ns, "agent": "a"}
        for ns in ("secret", "open")
    ]
    rows = [{**r, "user_id": "-", "embed_attempts": 2} for r in rows]
    out = await w._embed_rows(embedder, rows)
    assert out == [(None, w.HELD), ([0.5, 0.5], "")]  # the open namespace's vector is kept
    assert [json.loads(r.content)["input"] for r in sent] == [["open"]]  # none of `secret`
    hold = rows[0]["embed_retry_at"] - w.utc_now()
    assert timedelta(seconds=endpoint_posture.HOLD_S - 60) < hold
    assert hold <= timedelta(seconds=endpoint_posture.HOLD_S)
    assert rows[0]["embed_attempts"] == 2 and "embed_retry_at" not in rows[1]
    # Allowed with a reason, the host takes the restricted group's text.
    monkeypatch.setattr(
        settings, "model_endpoint_insecure_allowed", '{"emb.internal": "lab model server"}'
    )
    holds._reset_for_tests()
    again = await w._embed_rows(embedder, rows[:1])
    assert again == [([0.5, 0.5], "")] and json.loads(sent[-1].content)["input"] == ["secret"]


async def test_a_rebuild_holds_a_mirrors_chunks_and_embeds_the_orgs_others(
    plain_http_embedder, rebuild_seams
) -> None:
    """An org whose only restricted content is a mirror: re-embedding its chunks at a
    plain-HTTP endpoint sends none of the mirror's text and stages its rows to retry."""
    from server.core import naming
    from server.llm import endpoint_posture

    embedder, sent = plain_http_embedder
    mirror = naming.new_mirror_name()
    rows = [
        {"org": "acme", "namespace": ns, "content": f"text of {ns}"}
        for ns in ("docs", mirror, "notes")
    ]
    out = await rebuild_seams.rebuild_batch("chunks", rows, embedder)
    assert (out.rows_waiting, out.retry_after_s) == (1, endpoint_posture.HOLD_S)
    assert out.rows[1]["embedding"] == []
    assert [r["embedding"] for r in (out.rows[0], out.rows[2])] == [[0.5, 0.5]] * 2
    assert [json.loads(r.content)["input"] for r in sent] == [["text of docs"], ["text of notes"]]


async def test_a_rebuild_to_a_plain_http_target_the_settings_do_not_name_keeps_namespaces_apart(
    plain_http_embedder, rebuild_seams, monkeypatch
) -> None:
    """A dashboard switch rebuilds before it serves: the deployment's settings still name
    the endpoint it serves from, and no call has gone to the target's host yet. Each
    namespace is still its own call, so only the restricted one is held."""
    from server.insights.app.provider_rebuild_target import rebuild_target
    from server.llm import endpoint_posture

    _, sent = plain_http_embedder
    target_url = settings.embedding_base_url
    monkeypatch.setattr(settings, "embedding_base_url", "https://emb.example/v1")
    assert not endpoint_posture.keeps_namespaces_apart()
    target = rebuild_target(("compatible", "m", 2, target_url, False), None)
    rows = [
        {"org": "acme", "namespace": ns, "content": f"text of {ns}"}
        for ns in ("docs", "secret", "notes")
    ]
    out = await rebuild_seams.rebuild_batch("chunks", rows, target)
    assert (out.rows_waiting, out.retry_after_s) == (1, endpoint_posture.HOLD_S)
    assert out.rows[1]["embedding"] == []
    assert [r["embedding"] for r in (out.rows[0], out.rows[2])] == [[0.5, 0.5]] * 2
    assert [json.loads(r.content)["input"] for r in sent] == [["text of docs"], ["text of notes"]]
