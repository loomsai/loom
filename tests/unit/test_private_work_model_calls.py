"""A model call made under private work (`server.core.diagnostics.private_work`), the
scope a knowledge.search, search.query, memory.ask or knowledge.synthesize runs in once a
namespace it reads holds an active mirrored source, as does a native answer there, is
authorized and attributed against the org its request was admitted for, as outside it: a
switched-off org's rerank, chat or embedding is refused, a metered call names its
customer, and a call carrying a mirror's text to an insecure endpoint is held. That work's
logs and spans still name no org, and no model cache keeps what it embeds."""

from __future__ import annotations

import dataclasses
import json
import logging
from collections.abc import Iterator
from contextlib import AbstractContextManager, nullcontext
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import server.embedding._cache as ec
from server.clients import _http
from server.core import provider_keys
from server.core.diagnostics import codes_only, private_work, public_log
from server.core.errors import ModelEndpointInsecure
from server.embedding import local_rerank
from server.llm import customer
from server.llm import endpoint_posture as ep
from server.memory.app import rerank as R
from server.observability import degradations, genai
from server.settings import catalog, settings
from tests.unit._search_plan import NO_DEADLINE, section_plan
from tests.unit.identity_world import directory as directory  # the fixture
from tests.unit.identity_world import request_as
from tests.unit.memory_ask_world import ask_memory
from tests.unit.model_cache_fake import CacheTables, settle
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines
from tests.unit.posture_world import (
    MIRROR,
    ORG,
    knowledge_hit,
    memory_hit,
    wire_client,
)
from tests.unit.posture_world import ask as ask  # the fixture
from tests.unit.posture_world import assistant as assistant  # the fixture
from tests.unit.posture_world import sent as sent  # the fixture
from tests.unit.switch_state import switch_off

OFF = "off"  # an org whose admin switched its model calls off


def _admitted(org: str) -> None:
    """The identity the transport records for a search.query call it admitted."""
    genai.set_identity(org=org, namespace="team", user_id="ada", operation="search.query")


def _scope(private: bool) -> AbstractContextManager[None]:
    return private_work() if private else nullcontext()


def _candidates() -> list[R.RerankCandidate]:
    return [R.RerankCandidate(f"k{i}", "team", f"text {i}", "semantic", 0.5) for i in range(2)]


@pytest.fixture
def rerankers(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, str]]]:
    """What reached a reranker: the local cross-encoder's inference, and each post to
    Cohere or to an operator's endpoint with its headers."""
    done: list[tuple[str, dict[str, str]]] = []

    async def post(url: str, body: Any, headers: dict[str, str]) -> Any:
        done.append((url, headers))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"results": []})

    class _Scorer:
        async def scores(self, query: str, passages: list[str], budget: float, **kw: Any) -> Any:
            done.append(("local inference", {}))
            return [0.0] * len(passages)

    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
    monkeypatch.setattr(local_rerank, "reranker", lambda alias: _Scorer())
    monkeypatch.setattr(provider_keys, "rerank_key", lambda name: "k")
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"lab": "https://rerank.example/v1"}')
    monkeypatch.setattr(R, "_post", post)
    return done


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("endpoint", ["builtin:local", "builtin:cohere", "lab"])
async def test_a_switched_off_orgs_rerank_is_refused_under_private_work_too(
    rerankers: list[Any], endpoint: str, private: bool
) -> None:
    switch_off(OFF)
    _admitted(OFF)
    with _scope(private), pytest.raises(customer.ModelCallsDisabled):
        await R.rerank(endpoint=endpoint, prompt_template="", query="q", candidates=_candidates())
    assert rerankers == []


@pytest.mark.parametrize("private", [False, True])
async def test_a_switched_off_orgs_chat_is_refused_under_private_work_too(
    monkeypatch: pytest.MonkeyPatch, private: bool
) -> None:
    from server.llm import openai as chat_mod

    posted: list[str] = []

    class _Wire:
        async def post(self, url: str, **kw: Any) -> httpx.Response:
            posted.append(url)
            return httpx.Response(200, json={}, request=httpx.Request("POST", url))

    monkeypatch.setattr(chat_mod, "_http_client", lambda: _Wire())
    switch_off(OFF)
    _admitted(OFF)
    with _scope(private), pytest.raises(customer.ModelCallsDisabled):
        await chat_mod.OpenAILLMClient(model="gpt-4o-mini", api_key="k").complete("s", "u")
    assert posted == []


@pytest.fixture
def shared_tier(monkeypatch: pytest.MonkeyPatch) -> CacheTables:
    """The embedding cache's shared table, on, with the process tier empty."""
    import server.core.ch as ch_mod

    fake = CacheTables()
    monkeypatch.setattr(ch_mod, "get_client", lambda: fake)
    monkeypatch.setattr(settings, "embedding_cache_shared", True)
    monkeypatch.setattr(settings, "embedding_cache_shared_max_chars", 2000)
    ec._cache.clear()
    return fake


async def test_an_embedding_under_private_work_is_refused_when_switched_off_and_kept_nowhere(
    shared_tier: CacheTables,
) -> None:
    fetched: list[str] = []

    async def fetch(text: str) -> list[float]:
        fetched.append(text)
        return [1.0, 0.0]

    switch_off(OFF)
    _admitted(OFF)
    with private_work(), pytest.raises(customer.ModelCallsDisabled):
        await ec.cached_embed("m", "a mirrored passage", fetch, dim=2)
    assert fetched == []
    # An org whose calls go on is embedded, and its vector is cached in neither tier: a
    # later hit, or a row of the shared table, would carry what a mirror holds.
    _admitted(ORG)
    with private_work():
        _, hit = await ec.cached_embed("m", "a mirrored passage", fetch, dim=2)
    await settle()
    assert hit is False and fetched == ["a mirrored passage"]
    assert shared_tier.rows == {} and len(ec._cache) == 0
    _, hit = await ec.cached_embed("m", "a mirrored passage", fetch, dim=2)
    assert hit is False and len(fetched) == 2


@pytest.fixture
def metered(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "inference_customer_header", "X-Customer")
    monkeypatch.setattr(settings, "inference_feature_header", "X-Feature")


@pytest.mark.parametrize("private", [False, True])
async def test_a_metered_call_under_private_work_names_its_customer(
    rerankers: list[Any], metered: None, private: bool
) -> None:
    _admitted(ORG)
    with _scope(private):
        await R.rerank(
            endpoint="builtin:cohere", prompt_template="", query="q", candidates=_candidates()
        )
        assert customer.attribution() == customer.Attribution(ORG, "team", "", "ada")
    [(_, headers)] = rerankers
    assert (headers["X-Customer"], headers["X-Feature"]) == (ORG, "search.query")


def _plain_search(
    monkeypatch: pytest.MonkeyPatch,
    org: str,
    *,
    marked: bool,
    private: list[bool],
    namespace: str = "team",
    embedder: Any = None,
) -> Any:
    """A knowledge.search of `org`'s `namespace` over two ordinary documents, reranked by
    Cohere, its query embedded by `embedder`, by default the fake embedder (which checks
    the call's customer); `private` gets whether each query embedding ran under private
    work.

    `marked` is the plan `source_access.prepare` binds when a searched namespace holds an
    active mirrored source, whatever the hits: the search then runs under private work
    (`run_checked_search`)."""
    from server.embedding.fake import FakeNGramEmbedder
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import knowledge_search as app
    from server.knowledge.app import source_access, source_search_passes
    from server.knowledge.app.search import ChunkHit

    class _Noted:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        async def embed(self, text: str) -> list[float]:
            private.append(codes_only())
            return await self._inner.embed(text)

    hits = [(namespace, [ChunkHit(namespace, f"doc:{n}", 0, n, [], 0.1, score=0.9) for n in "ab"])]
    proofs = SimpleNamespace(mirrored=False)
    monkeypatch.setattr(
        source_search_passes, "SearchPasses", lambda _plan: SimpleNamespace(proofs=proofs)
    )
    queries = _Noted(embedder or FakeNGramEmbedder(dim=8))
    monkeypatch.setattr(app, "get_embedder", lambda: queries)
    monkeypatch.setattr(app, "_rerank_endpoint", lambda _input: "builtin:cohere")
    monkeypatch.setattr(app, "_namespaces_search", lambda *_a, **_k: None)
    monkeypatch.setattr(app, "_search_marked", AsyncMock(return_value=(hits, hits, 0)))
    monkeypatch.setattr(app, "_search_private_first", AsyncMock(return_value=hits))
    monkeypatch.setattr(app, "_missed", lambda *_a, **_k: False)
    monkeypatch.setattr(
        app.hit_marks, "read", AsyncMock(return_value=app.hit_marks.ServedPage({}, {}))
    )
    degradations.begin()
    genai.set_identity(org=org, namespace=namespace, user_id="ada", operation="knowledge.search")
    request = app.SearchRequest(
        KnowledgeSearchInput(org=org, namespace=namespace, query="q"), (namespace,), ()
    )
    return app.run_checked_search(request, source_access.ReadPlan(org, marked=marked))


@pytest.mark.parametrize("marked", [False, True])
async def test_a_knowledge_search_beside_a_mirrored_source_is_refused_when_switched_off(
    monkeypatch: pytest.MonkeyPatch, rerankers: list[Any], marked: bool
) -> None:
    switch_off(OFF)
    private: list[bool] = []
    with pytest.raises(customer.ModelCallsDisabled):
        await _plain_search(monkeypatch, OFF, marked=marked, private=private)
    assert private == [marked]
    assert rerankers == []


@pytest.mark.parametrize("marked", [False, True])
async def test_a_metered_knowledge_search_beside_a_mirrored_source_names_its_customer(
    monkeypatch: pytest.MonkeyPatch, rerankers: list[Any], metered: None, marked: bool
) -> None:
    private: list[bool] = []
    checked = await _plain_search(monkeypatch, ORG, marked=marked, private=private)
    assert private == [marked]
    assert [h.source_uri for h in checked.output.results] == ["doc:a", "doc:b"]
    [(_, headers)] = rerankers
    assert (headers["X-Customer"], headers["X-Feature"]) == (ORG, "knowledge.search")


@pytest.mark.parametrize("private", [False, True])
async def test_identity_headers_reach_the_gateway_under_private_work(
    directory: Any,
    monkeypatch: pytest.MonkeyPatch,
    private: bool,
) -> None:
    """LOOM_INFERENCE_IDENTITY_HEADERS_JSON names the token's person, the org, the
    namespace and the user on the request a rerank sends through the model client."""
    from tests.unit.model_client import through_the_model_client

    monkeypatch.setattr(settings, "inference_gateway_hosts", "gateway.example")
    monkeypatch.setattr(settings, "model_endpoint_insecure_allowed", '{"gateway.example": "t"}')
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"gw": "https://gateway.example/r"}')
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"ranked": []})

    client = through_the_model_client(monkeypatch)
    monkeypatch.setattr(client, "_transport", httpx.MockTransport(answer))
    request_as("sso-alice", service=False, namespace="ns", user_id="end-user-1")
    with _scope(private):
        await R.rerank(endpoint="gw", prompt_template="", query="q", candidates=_candidates())
    [request] = seen
    named = {k: request.headers.get(k) for k in ("X-Actor", "X-Org", "X-Namespace", "X-User")}
    assert named == {
        "X-Actor": "alice@example.com",
        "X-Org": ORG,
        "X-Namespace": "ns",
        "X-User": "end-user-1",
    }


@pytest.mark.parametrize("marked", [False, True])
async def test_a_search_query_section_beside_a_mirrored_source_is_refused_when_switched_off(
    monkeypatch: pytest.MonkeyPatch, marked: bool
) -> None:
    """`search_sections` runs every section under private work when its knowledge plan is
    marked: a section's model call (here the query embedding) is still the org's."""
    from server.core.read_envelope import LegCoverage
    from server.embedding.fake import FakeNGramEmbedder
    from server.knowledge.app.source_access import ReadPlan
    from server.memory.app.loom_search import fanout, sections

    outcomes: list[str] = []
    private: list[bool] = []  # whether the section ran under private work

    class _Embeds:
        name = "memory"

        def applies(self, plan: sections.SearchPlan) -> LegCoverage | None:
            return None

        async def run(self, plan: sections.SearchPlan) -> sections.SectionResult:
            private.append(codes_only())
            try:
                await FakeNGramEmbedder(dim=8).embed(plan.query)
                outcomes.append("embedded")
            except customer.ModelCallsDisabled:
                outcomes.append("refused")
            # Served as skipped: only the call's outcome is read.
            return sections.SectionResult(
                "memory", {}, LegCoverage(leg="memory", state="skipped", reason="filtered_out")
            )

    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_Embeds())
    switch_off(ORG)
    genai.set_identity(org=ORG, namespace="home", operation="search.query")
    plan = dataclasses.replace(
        section_plan("memory"), knowledge=("knowledge", ReadPlan(ORG, marked=marked))
    )
    await fanout.search_sections(plan, NO_DEADLINE)
    assert outcomes == ["refused"]
    assert private == [marked]


@pytest.fixture
def plain_http_wire(
    sent: list[httpx.Request], monkeypatch: pytest.MonkeyPatch
) -> list[httpx.Request]:
    """A keyless operator reranker at a plain-HTTP host, on the model client: what reached
    its wire (posture_world's `sent`, where namespace `secret` of ORG is restricted)."""
    monkeypatch.setattr(_http, "get_model_client", lambda: wire_client(sent))
    monkeypatch.setattr(settings, "rerank_endpoints_json", '{"lab": "http://rerank.example/v1"}')
    return sent


@pytest.mark.parametrize("private", [False, True])
async def test_a_rerank_carrying_a_mirrors_text_is_held_from_an_insecure_endpoint(
    plain_http_wire: list[httpx.Request], private: bool
) -> None:
    """search.query's knowledge rerank runs under private work once it reads a mirror."""
    from server.knowledge.app.knowledge_search import _rerank

    _admitted(ORG)
    mirrored = [knowledge_hit("team"), knowledge_hit("team", stored_in=MIRROR)]
    with _scope(private):
        assert await _rerank("lab", "q", mirrored, 2) == (mirrored, 0)
    assert plain_http_wire == []


class _WireEmbedder:
    """An embedder reached keyless over plain HTTP through the model client."""

    model_name = "wire"

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        url = "http://emb.example/v1/embeddings"
        await _http.get_model_client().post(url, json={"input": texts})
        return [[1.0, 0.0] for _ in texts]

    async def embed(self, text: str) -> list[float]:
        return (await self.embed_many([text]))[0]


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("stored", ["mirror", "restricted"])
async def test_span_narrowing_of_a_mirrors_or_restricted_hit_is_held_from_an_insecure_embedder(
    plain_http_wire: list[httpx.Request], stored: str, private: bool
) -> None:
    """knowledge.search with `narrow_spans` embeds the sentence windows of its hits. The
    request is for `team`: a hit a mirror stores, or one of restricted `secret` (a search
    across namespaces), is judged by where it is stored."""
    from server.knowledge.app.knowledge_search import _narrow_spans

    _admitted(ORG)
    held = (
        knowledge_hit("team", stored_in=MIRROR) if stored == "mirror" else knowledge_hit("secret")
    )
    ordinary = knowledge_hit("team")
    for hit in (held, ordinary):
        hit.content = "One fact here. Two facts here. Three facts here."
    with _scope(private), degradations.scoped() as notes:
        await _narrow_spans(_WireEmbedder(), [1.0, 0.0], [held])
        assert plain_http_wire == [] and not held.span  # held: the chunk is kept
        assert [n.split(" (")[0] for n in notes] == ["knowledge: spans_unnarrowed"]
        await _narrow_spans(_WireEmbedder(), [1.0, 0.0], [ordinary])
    assert len(plain_http_wire) == 1 and ordinary.span


@pytest.mark.parametrize("private", [False, True])
async def test_span_narrowing_of_a_page_holding_a_mirrors_hit_leaves_every_hit_unnarrowed(
    plain_http_wire: list[httpx.Request], private: bool
) -> None:
    """The windows of every hit on the page go to the embedder in one call, judged by each
    namespace storing one: a page with a mirror's hit beside an ordinary one sends
    nothing, and neither hit gets a span."""
    from server.knowledge.app.knowledge_search import _narrow_spans

    _admitted(ORG)
    ordinary, held = knowledge_hit("team"), knowledge_hit("team", stored_in=MIRROR)
    for hit in (ordinary, held):
        hit.content = "One fact here. Two facts here. Three facts here."
    with _scope(private), degradations.scoped() as notes:
        await _narrow_spans(_WireEmbedder(), [1.0, 0.0], [ordinary, held])
        assert [n.split(" (")[0] for n in notes] == ["knowledge: spans_unnarrowed"]
    assert plain_http_wire == []
    assert not ordinary.span and not held.span


@pytest.mark.parametrize("marked", [False, True])
async def test_a_query_embedding_for_a_restricted_namespace_is_held_from_an_insecure_embedder(
    monkeypatch: pytest.MonkeyPatch, plain_http_wire: list[httpx.Request], marked: bool
) -> None:
    """A knowledge.search of restricted `secret` embeds its query for that namespace, marked
    or not: held from a keyless plain-HTTP embedder, it answers 503 and sends nothing."""
    private: list[bool] = []
    search = _plain_search(
        monkeypatch,
        ORG,
        marked=marked,
        private=private,
        namespace="secret",
        embedder=_WireEmbedder(),
    )
    with pytest.raises(ModelEndpointInsecure) as held:
        await search
    assert private == [marked]
    assert held.value.status_code == 503
    assert plain_http_wire == []


@pytest.mark.parametrize("marked", [False, True])
async def test_a_search_query_section_held_from_an_insecure_embedder_is_reported_unavailable(
    monkeypatch: pytest.MonkeyPatch, plain_http_wire: list[httpx.Request], marked: bool
) -> None:
    """A search.query of restricted `secret` whose memory section embeds its query to a
    keyless plain-HTTP embedder: that section alone fails, its leg `unavailable` with the
    hold's code and named in `degraded`, while the profile section serves. Marked, every
    section runs under private work (`search_sections`)."""
    from server.core.read_envelope import LegCoverage
    from server.knowledge.app.source_access import ReadPlan
    from server.memory.app.loom_search import fanout, sections

    private: list[bool] = []  # whether the section ran under private work

    class _Embeds:
        name = "memory"

        def applies(self, plan: sections.SearchPlan) -> LegCoverage | None:
            return None

        async def run(self, plan: sections.SearchPlan) -> sections.SectionResult:
            private.append(codes_only())
            await _WireEmbedder().embed(plan.query)
            # Served as skipped: only whether the call was held is read.
            return sections.SectionResult(
                "memory", {}, LegCoverage(leg="memory", state="skipped", reason="filtered_out")
            )

    class _Serves:
        name = "profile"

        def applies(self, plan: sections.SearchPlan) -> LegCoverage | None:
            return None

        async def run(self, plan: sections.SearchPlan) -> sections.SectionResult:
            return sections.SectionResult(
                "profile", {"results": []}, LegCoverage(leg="profile", state="searched")
            )

    monkeypatch.setattr(sections, "_SECTIONS", {})
    sections.register_section(_Embeds())
    sections.register_section(_Serves())
    genai.set_identity(org=ORG, namespace="secret", operation="search.query")
    plan = section_plan("memory", "profile")
    plan = dataclasses.replace(
        plan,
        input=plan.input.model_copy(update={"namespace": "secret"}),
        namespace="secret",
        namespaces=("secret",),
        knowledge=("knowledge", ReadPlan(ORG, marked=marked)),
    )
    with degradations.scoped() as notes:
        _, coverage = await fanout.search_sections(plan, NO_DEADLINE)
    assert private == [marked]
    legs = {leg.leg: (leg.state, leg.reason) for leg in coverage.legs}
    assert legs["memory"] == ("unavailable", "MODEL_ENDPOINT_INSECURE")
    assert legs["profile"][0] == "searched"
    assert [n.split(" (")[0] for n in notes] == ["loom_search: memory_leg_dropped"]
    assert plain_http_wire == []


@pytest.mark.parametrize("marked", [False, True])
async def test_a_context_pack_section_held_from_an_insecure_embedder_is_left_out(
    monkeypatch: pytest.MonkeyPatch, plain_http_wire: list[httpx.Request], marked: bool
) -> None:
    """A context.pack of restricted `secret` whose knowledge section embeds its query to a
    keyless plain-HTTP embedder: the pack leaves that section out, with the hold's code in
    `failed` and the section named in `degraded`, and answers the others. Marked, the
    sections run under private work (`run_checked_pack`)."""
    from server.knowledge.app import knowledge_search, source_access
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app import context_pack as cp

    served: list[str] = []
    private: list[bool] = []  # whether the section ran under private work

    async def knowledge() -> None:
        private.append(codes_only())
        await _WireEmbedder().embed("deploy day")

    async def profile() -> None:
        served.append("profile")

    request = SimpleNamespace(namespaces=("secret",))
    plan = source_access.ReadPlan(ORG, marked=marked)
    monkeypatch.setattr(knowledge_search, "resolve_search", AsyncMock(return_value=request))
    monkeypatch.setattr(source_access, "prepare", AsyncMock(return_value=plan))
    monkeypatch.setattr(
        cp, "_section_work", lambda *_: {"knowledge": knowledge(), "profile": profile()}
    )
    genai.set_identity(org=ORG, namespace="secret", user_id="ada", operation="context.pack")
    pack = ContextPackInput(
        org=ORG, namespace="secret", agent="a", query="deploy day", include_knowledge=True
    )
    with degradations.scoped() as notes:
        checked = await cp.run_checked_pack(pack)
    assert checked.marked is marked and private == [marked]
    assert checked._prefix.failed == {"knowledge": "MODEL_ENDPOINT_INSECURE"}
    assert [n.split(" (")[0] for n in notes] == ["context.pack: knowledge_dropped"]
    assert served == ["profile"]
    assert plain_http_wire == []


@pytest.fixture
def plain_http_chat(
    sent: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> list[httpx.Request]:
    """The answering model a keyless local server at a plain-HTTP host, on the model
    client, which checks the call's customer before it sends, as every model client does:
    what reached its wire (posture_world's `sent`, where `secret` is
    restricted)."""
    import server.llm.client as llm_client
    from server.llm import openai as chat_mod
    from server.llm.local import LocalLLMClient

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        choice = {"message": {"content": "An answer [k0]."}, "finish_reason": "stop"}
        return httpx.Response(200, json={"choices": [choice]})

    wire = _http._build(
        transport=httpx.MockTransport(answer), event_hooks={"request": [_http._on_request]}
    )
    monkeypatch.setattr(settings, "local_llm_base_url", "http://llm.internal/v1")
    monkeypatch.setattr(chat_mod, "_http_client", lambda: wire)
    monkeypatch.setattr(llm_client, "get_llm_client", lambda: LocalLLMClient(model="m"))
    monkeypatch.setattr(settings, "memory_ask_synth_model", "")
    return sent


@pytest.fixture
def judged_private(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Whether each model call's `customer.require()`, which every model client calls
    before it sends, ran under private work."""
    judged: list[bool] = []
    require = customer.require

    async def noted() -> customer.Customer:
        judged.append(codes_only())
        return await require()

    monkeypatch.setattr(customer, "require", noted)
    return judged


@pytest.fixture
def marked_ask(
    ask: SimpleNamespace,
    plain_http_chat: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> SimpleNamespace:
    """posture_world's memory.ask on `open`, answered by `plain_http_chat` and
    admitted as the transport admits it (no `for_org`). Its knowledge plan is marked, as
    source access marks one beside an active mirrored source, so the whole answer runs
    under `prepared.scope()`. Its search finds two rows of `open`; `run(org)` answers for
    `org`."""
    from server.knowledge.app.hit_documents import stored_at
    from server.knowledge.app.source_access import ReadPlan
    from server.memory.app.ask import pipeline, source_context
    from server.memory.app.ask.context_blocks import AskBlock

    async def prepare(input: Any, question: str, **_: Any) -> source_context.PreparedKnowledge:
        return source_context.PreparedKnowledge(None, ReadPlan(input.org, marked=True))

    class _Knowledge:
        """The passages `ask.passages` holds, current and fresh."""

        passages = None

        @property
        def mirrored(self) -> bool:
            return any(stored_at(h)[0] == MIRROR for h in ask.passages)

        def fresh(self) -> bool:
            return True

        async def require(self) -> None:
            return None

        async def current(self) -> AskBlock:
            return AskBlock("KNOWLEDGE PASSAGES: ...", len(ask.passages), tuple(ask.passages))

    async def knowledge(*args: object, **kwargs: object) -> _Knowledge:
        return _Knowledge()

    monkeypatch.setattr(source_context, "prepare_knowledge", prepare)
    monkeypatch.setattr(pipeline, "knowledge_passages", knowledge)

    async def run(org: str) -> Any:
        genai.set_identity(org=org, namespace="open", user_id="ada", operation="memory.ask")
        return await ask_memory(org=org, namespace="open")

    ask.found, ask.run = [memory_hit("k0"), memory_hit("k1")], run
    return ask


async def test_a_marked_memory_ask_of_a_switched_off_org_is_refused(
    marked_ask: SimpleNamespace, plain_http_chat: list[httpx.Request], judged_private: list[bool]
) -> None:
    switch_off(OFF)
    with pytest.raises(customer.ModelCallsDisabled) as off:
        await marked_ask.run(OFF)
    assert (off.value.status_code, off.value.code) == (403, "MODEL_CALLS_DISABLED")
    assert plain_http_chat == []
    assert judged_private == [True]


async def test_a_marked_memory_ask_carrying_a_mirrors_passage_is_held_from_an_insecure_model(
    marked_ask: SimpleNamespace, plain_http_chat: list[httpx.Request], judged_private: list[bool]
) -> None:
    marked_ask.passages = [knowledge_hit("open", stored_in=MIRROR)]
    with pytest.raises(ModelEndpointInsecure) as held:
        await marked_ask.run(ORG)
    assert held.value.status_code == 503
    assert plain_http_chat == []
    assert judged_private == [True]
    marked_ask.passages = [knowledge_hit("open")]
    await marked_ask.run(ORG)
    assert plain_http_chat
    assert set(judged_private) == {True}  # every call it made


@pytest.fixture
def marked_synthesis(plain_http_chat: list[httpx.Request], monkeypatch: pytest.MonkeyPatch) -> Any:
    """knowledge.synthesize of `open` on `plain_http_chat`, beside an active mirrored
    source: source access marks its plan, so the whole synthesis runs under private work and
    reads its corpus through `source_corpus.load`. `run(org, *stored_at)` synthesizes one
    chunk per stored address (None: the chunk's own) for `org`, admitted as the transport
    admits it."""
    from server.knowledge.api.models_knowledge import KnowledgeSynthesizeInput
    from server.knowledge.app import source_access, source_corpus
    from server.knowledge.app import synthesize as app
    from server.memory.domain.corpus_synthesis import CorpusChunk

    chunks: list[CorpusChunk] = []

    async def prepare(org: str, namespaces: list[str]) -> source_access.ReadPlan:
        return source_access.ReadPlan(org, marked=True)

    async def load(*args: object, **kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(chunks=list(chunks), documents=1, proofs=None, hidden_omitted=0)

    async def marked(org: str, namespace: str, read: list[CorpusChunk]) -> tuple:
        return read, {}

    async def under_cap(org: str, namespace: str, *, user_id: str = "") -> bool:
        return False

    monkeypatch.setattr(source_access, "prepare", prepare)
    monkeypatch.setattr(source_corpus, "load", load)
    monkeypatch.setattr(app, "_marked", marked)
    monkeypatch.setattr("server.observability.budget.namespace_over_cap", under_cap)
    monkeypatch.setattr("server.embedding.get_embedder", lambda: SimpleNamespace(model_name="e"))

    async def run(org: str, *stored_at: tuple[str, str] | None) -> object:
        chunks[:] = [CorpusChunk("doc", i, "text", stored_at=at) for i, at in enumerate(stored_at)]
        genai.set_identity(
            org=org, namespace="open", user_id="ada", operation="knowledge.synthesize"
        )
        request = KnowledgeSynthesizeInput(
            org=org, namespace="open", source_uris=["doc"], task="sum up"
        )
        return await app.handle_knowledge_synthesize(request)

    return run


async def test_a_marked_synthesis_of_a_switched_off_org_is_refused(
    marked_synthesis: Any, plain_http_chat: list[httpx.Request], judged_private: list[bool]
) -> None:
    switch_off(OFF)
    with pytest.raises(customer.ModelCallsDisabled):
        await marked_synthesis(OFF, None)
    assert plain_http_chat == []
    assert judged_private == [True]


async def test_a_marked_synthesis_of_a_mirrors_chunk_is_held_from_an_insecure_model(
    marked_synthesis: Any, plain_http_chat: list[httpx.Request], judged_private: list[bool]
) -> None:
    with pytest.raises(ModelEndpointInsecure):
        await marked_synthesis(ORG, None, (MIRROR, "stored"))
    assert plain_http_chat == []
    assert judged_private == [True]
    await marked_synthesis(ORG, None)
    assert plain_http_chat
    assert set(judged_private) == {True}  # every call it made


@pytest.fixture
def mirrored_answer(
    assistant: Any,
    sent: list[httpx.Request],
    monkeypatch: pytest.MonkeyPatch,
) -> Any:
    """posture_world's native answer on `open`, streamed by `runtime.stream`
    from a ticket admitted beside an active mirrored source, which runs each step of the
    answer under private work. Its model is the HTTP agent client (`HTTPAgentModel`) on a
    keyless local server at a plain-HTTP host; what reached its wire is `sent`.
    `run(org, question, reads_mirrors=)` answers for `org`, admitted as the assistant
    route admits it."""
    from server.assistant.app import runtime
    from server.llm import agent as model
    from server.llm import agent_http

    frames = [
        {"choices": [{"delta": {"content": "An answer."}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 1}},
    ]
    streamed = "".join(f"data: {json.dumps(f)}\n\n" for f in frames) + "data: [DONE]\n\n"

    def answer(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, text=streamed, headers={"content-type": "text/event-stream"})

    wire = _http._build(
        transport=httpx.MockTransport(answer), event_hooks={"request": [_http._on_request]}
    )
    monkeypatch.setattr(settings, "local_llm_base_url", "http://llm.internal/v1")
    monkeypatch.setattr(agent_http, "get_model_client", lambda: wire)
    monkeypatch.setattr(model, "model_for", lambda *_: agent_http.HTTPAgentModel("local", "m"))

    async def run(org: str, question: str, *, reads_mirrors: bool = False) -> None:
        genai.set_identity(
            org=org, namespace="open", operation=runtime.ASSISTANT_OP, capture_level="off"
        )
        ticket = runtime.Ticket(
            org, "open", "t", 0, "viewer", mirrored=True, reads_mirrors=reads_mirrors
        )
        asked = [{"role": "user", "content": question}]
        async for _ in runtime.stream(ticket, asked, runtime.Answer()):
            pass

    return run


async def test_a_mirrored_assistant_answer_of_a_switched_off_org_is_refused_while_it_streams(
    mirrored_answer: Any,
    sent: list[httpx.Request],
    judged_private: list[bool],
) -> None:
    """The org's switch turned off after the answer was admitted."""
    switch_off(OFF)
    with pytest.raises(customer.ModelCallsDisabled):
        await mirrored_answer(OFF, "our deployment policy")
    assert sent == []
    assert judged_private == [True]


async def test_a_mirrored_assistant_answer_reading_mirrors_is_held_from_an_insecure_model(
    mirrored_answer: Any,
    sent: list[httpx.Request],
    judged_private: list[bool],
) -> None:
    with pytest.raises(ModelEndpointInsecure):
        await mirrored_answer(ORG, "our deployment policy", reads_mirrors=True)
    assert sent == []
    assert judged_private == [True]
    await mirrored_answer(ORG, "our deployment policy")
    assert [str(r.url) for r in sent] == ["http://llm.internal/v1/chat/completions"]
    assert set(judged_private) == {True}  # every call it made


@pytest.fixture
def spans(monkeypatch: pytest.MonkeyPatch) -> Iterator[InMemorySpanExporter]:
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(
        trace,
        "get_tracer",
        lambda name, *args, tracer_provider=None, **kwargs: provider.get_tracer(
            name, *args, **kwargs
        ),
    )
    yield exporter
    provider.shutdown()


@pytest.mark.parametrize("kind", NOT_PUBLIC)
async def test_a_hold_while_diagnostics_are_not_public_names_no_org_or_slot(
    plain_http_wire: list[httpx.Request],
    spans: InMemorySpanExporter,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    kind: NotPublic,
) -> None:
    from server.knowledge.app.knowledge_search import _rerank

    _admitted(ORG)
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, ep.log)  # what caplog's filter would hide
    with caplog.at_level(logging.WARNING, logger=ep.__name__):
        with not_public(kind):
            assert genai.admitted_org() == ORG
            assert genai.cache_org() == ("" if kind == "private_work" else ORG)
            await _rerank("lab", "q", [knowledge_hit("team", stored_in=MIRROR)], 1)  # held
        traced_before = [s.name for s in spans.get_finished_spans()]
        assert lines == []
        # The same hold under an ordinary request is logged naming the org: the first used
        # up no minute of its log line.
        await _rerank("lab", "q", [knowledge_hit("team", stored_in=MIRROR)], 1)
    assert f"a call for {ORG}/team carrying text of {ORG}/{MIRROR} " in caplog.text
    assert plain_http_wire == []
    if kind == "private_work":  # private work opens no span
        assert traced_before == []
        assert [s.name for s in spans.get_finished_spans()] == ["rerank.http"]


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_keyless_model_client_built_where_diagnostics_are_not_public_is_not_kept(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, kind: NotPublic
) -> None:
    """A marked `memory.ask` that first builds the default client, or its `mid_model`'s,
    for a provider with no key falls back to the fake client and writes no line: neither
    client is kept, so the next ordinary build logs the fallback, once. A keyed model's
    client is kept wherever it is built."""
    from server.llm import client as llm_client

    monkeypatch.setattr(llm_client, "provider_key_missing", lambda p: p == "anthropic")
    monkeypatch.setattr(settings, "llm_provider", "anthropic")
    monkeypatch.setattr(settings, "llm_model", "claude-sonnet-x")
    monkeypatch.setattr(settings, "llm_fallback_model", "")
    monkeypatch.setattr(llm_client, "_cached", None)
    monkeypatch.setattr(llm_client, "_override_cache", {})
    monkeypatch.setattr(llm_client, "_wrapped_cache", {})
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    log = logging.getLogger(llm_client.__name__)
    lines = unfiltered_lines(monkeypatch, log)  # what caplog's filter would hide
    with caplog.at_level(logging.WARNING, logger=log.name):
        with not_public(kind):
            default = llm_client.get_llm_client()
            mid = llm_client.get_llm_client_for_model("claude-opus-x")
            keyed = llm_client.get_llm_client_for_model("fake-kept")
        assert lines == []
        assert llm_client.get_llm_client() is not default
        assert llm_client.get_llm_client_for_model("claude-opus-x") is not mid
        assert llm_client.get_llm_client() is llm_client.get_llm_client()
        assert llm_client.get_llm_client_for_model("claude-opus-x") is (
            llm_client.get_llm_client_for_model("claude-opus-x")
        )
        assert llm_client.get_llm_client_for_model("fake-kept") is keyed
    assert [r.getMessage() for r in caplog.records] == [
        "LOOM_LLM_PROVIDER=anthropic but its API key is not set; falling back to the fake "
        "LLM client. Set the key to enable real conversation extraction / entity tagging.",
        "LOOM_LLM_PROVIDER=anthropic but its API key is not set; falling back to the fake "
        "LLM client for stage override model='claude-opus-x'.",
    ]


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_keyless_fallback_model_built_where_diagnostics_are_not_public_is_not_kept(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, kind: NotPublic
) -> None:
    """A keyed model whose LOOM_LLM_FALLBACK_MODEL's provider has no key: the default
    client and a `mid_model`'s, built under private work or later in a marked request,
    wrap a fallback client built with no line, and neither is kept, so the next ordinary
    build logs the fallback model's line once and is kept."""
    from server.llm import client as llm_client
    from server.llm.fallback import FallbackLLMClient

    monkeypatch.setattr(llm_client, "provider_key_missing", lambda p: p == "anthropic")
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(settings, "llm_model", "fake-primary")
    monkeypatch.setattr(settings, "llm_fallback_model", "claude-fallback-x")
    monkeypatch.setattr(llm_client, "_cached", None)
    monkeypatch.setattr(llm_client, "_override_cache", {})
    monkeypatch.setattr(llm_client, "_wrapped_cache", {})
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    log = logging.getLogger(llm_client.__name__)
    lines = unfiltered_lines(monkeypatch, log)  # what caplog's filter would hide
    with caplog.at_level(logging.WARNING, logger=log.name):
        with not_public(kind):
            default = llm_client.get_llm_client()
            mid = llm_client.get_llm_client_for_model("fake-mid")
        assert lines == []
        assert isinstance(default, FallbackLLMClient) and isinstance(mid, FallbackLLMClient)
        assert llm_client.get_llm_client() is not default
        assert llm_client.get_llm_client_for_model("fake-mid") is not mid
        assert llm_client.get_llm_client() is llm_client.get_llm_client()
        assert llm_client.get_llm_client_for_model("fake-mid") is (
            llm_client.get_llm_client_for_model("fake-mid")
        )
    assert [r.getMessage() for r in caplog.records] == [
        "LOOM_LLM_PROVIDER=anthropic but its API key is not set; falling back to the fake "
        "LLM client for stage override model='claude-fallback-x'."
    ]


@pytest.mark.parametrize("kind", NOT_PUBLIC)
async def test_a_once_a_process_line_met_while_diagnostics_are_not_public_is_not_spent(
    metered: None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    kind: NotPublic,
) -> None:
    """A local reranker whose model failed to load is logged once per process
    (`LogOnce`). With the customer header set, a call under private work reaches it; a
    first failure there or later in a marked request writes no line and keeps no key, so
    the same failure under an ordinary request is logged. Provider health counts both."""
    from server.observability import provider_health

    class _Unloaded:
        async def scores(self, query: str, passages: list[str], budget: float) -> Any:
            raise local_rerank.Unready("jina-v1-tiny", OSError("no route to the model host"))

    failures: list[str] = []
    monkeypatch.setattr(catalog, "fastembed_installed", lambda: True)
    monkeypatch.setattr(local_rerank, "reranker", lambda alias: _Unloaded())
    monkeypatch.setattr(R, "_LOCAL_LOAD_FAILED_LOGGED", R.LogOnce())
    monkeypatch.setattr(provider_health, "record_failure", lambda p, err: failures.append(p))
    _admitted(ORG)
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, R.log)  # what caplog's filter would hide
    with caplog.at_level(logging.WARNING, logger=R.log.name):
        with not_public(kind):
            await R.rerank(
                endpoint="builtin:local", prompt_template="", query="q", candidates=_candidates()
            )
        assert lines == []
        await R.rerank(
            endpoint="builtin:local", prompt_template="", query="q", candidates=_candidates()
        )
    assert [r.getMessage() for r in caplog.records] == [
        "builtin:local:jina-v1-tiny failed to load (OSError('no route to the model host')); "
        "searches keep their input order and the load is tried again after 60 s"
    ]
    assert failures == ["rerank:local", "rerank:local"]
