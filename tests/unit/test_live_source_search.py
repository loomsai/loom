"""Live search owns private work until cancellation or final publication."""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import AsyncExitStack, asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
import pytest_asyncio

from server.auth.session_protection import protected_for, request_declaration
from server.core import request_tail, request_work
from server.core.diagnostics import codes_only
from server.knowledge.app import live_search
from server.knowledge.domain.sources import MIRRORED_ACCESS
from server.memory.api.models_loom_search import SearchInput
from tests.unit.principals import acting_as, principal


@asynccontextmanager
async def _request(auth, *, bag=True, tail=True, protected=True):
    async with AsyncExitStack() as stack:
        stack.enter_context(request_work.http_owner({}))
        headers = [(b"x-loom-session-protection", b"v1")] if protected else []
        stack.enter_context(request_declaration({"headers": headers}))
        stack.enter_context(acting_as(auth))
        work = request_work.RequestWork()
        if bag:
            stack.enter_context(request_work.bind(work))
        if tail:
            await stack.enter_async_context(request_tail.streaming_scope())
        yield work


@pytest.fixture
def native(monkeypatch, request):
    from server.knowledge.store import mirror_latch
    from server.settings import settings

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "knowledge_mirrored_sources_enabled", True)
    auth = principal("viewer", org="org", namespaces=("allowed",), service_account=False)
    kind = getattr(request, "param", "gdrive")
    source = SimpleNamespace(
        namespace="allowed",
        name="personal",
        source_id="original-source",
        active=True,
        credential_mode="connected",
        owner_subject="canonical@example.test",
        access=MIRRORED_ACCESS,
        kind=kind,
        items=[{"type": "project", "id": "22345678-1234-1234-1234-123456789abc"}],
    )
    state = SimpleNamespace(
        auth=auth,
        source=source,
        sources=[source],
        registrations={(source.namespace, source.name, source.source_id): source},
        hits={},
        events=[],
        resolutions=[],
        authorities=[],
        access=object(),
        deadline=None,
        revoked=False,
        revocation_seen=False,
        block=False,
        started=asyncio.Event(),
        closed=asyncio.Event(),
    )
    hit = live_search.live_provider_search.LiveProviderHit(
        "private-id",
        "Private title",
        {
            "gdrive": "https://drive.google.com/file/d/private-id",
            "notion": "https://notion.so/private-id",
            "linear": "https://linear.app/document/private-id",
        }[kind],
        kind,
        "private excerpt",
    )

    state.hits[source.source_id] = [hit]

    def private(stage):
        state.events.append(stage)
        assert request_work.mirror_marked()
        assert request_work.http_mirror_marked()
        if stage in ("subject", "sources", "latch", "resolve", "provider"):
            assert request_tail.required_active()
        assert protected_for(auth)
        assert codes_only()

    async def own_subject(actual):
        private("subject")
        assert actual is auth
        return "org", "canonical@example.test"

    async def connected_sources(org, subject):
        private("sources")
        assert (org, subject) == ("org", "canonical@example.test")
        return state.sources

    async def ensure(*, ch=None, reuse_kept=False):
        private("latch")

    class Authority:
        def __init__(self, selected, deadline):
            self.source = selected
            self.deadline = deadline

        async def run(self, callback):
            private("authority")
            if asyncio.get_running_loop().time() >= self.deadline:
                raise TimeoutError("authority expired")
            if state.revoked:
                state.revocation_seen = True
                raise RuntimeError("authority revoked")
            return await callback(state.access)

    async def resolve(org, namespace, name, *, deadline, expected_source_id):
        private("resolve")
        assert org == "org"
        matched = state.registrations[namespace, name, expected_source_id]
        state.resolutions.append((namespace, name, expected_source_id, deadline))
        state.deadline = deadline
        authority = Authority(matched, deadline)
        state.authorities.append(authority)
        return authority

    async def search(selected, access, query, *, top_k, deadline):
        private("provider")
        assert selected is source and access is state.access
        assert query == "question" and top_k == 2
        assert deadline <= state.deadline
        state.started.set()
        try:
            if state.block:
                await asyncio.Event().wait()
            return [hit]
        finally:
            state.closed.set()

    async def revalidate(selected, access, actual_hit, *, deadline):
        private("membership")
        assert (
            selected is state.registrations[selected.namespace, selected.name, selected.source_id]
        )
        assert access is state.access
        assert any(actual_hit is hit for hit in state.hits[selected.source_id])
        assert deadline == state.deadline
        return True

    monkeypatch.setattr(live_search.connected_accounts, "own_subject", own_subject)
    monkeypatch.setattr(live_search.source_store, "connected_sources", connected_sources)
    monkeypatch.setattr(live_search.connected_accounts, "resolve", resolve)
    monkeypatch.setattr(mirror_latch, "ensure", ensure)
    monkeypatch.setattr(live_search.live_provider_search, "search", search)
    monkeypatch.setattr(live_search.live_provider_search, "revalidate", revalidate)
    return state


@pytest.mark.parametrize("missing", ["bag", "tail", "protection"])
async def test_live_search_requires_real_request_privacy_ownership(native, missing):
    async with _request(
        native.auth, bag=missing != "bag", tail=missing != "tail", protected=missing != "protection"
    ):
        assert await live_search.search("org", ["allowed"], "question", top_k=2) is None
    assert native.events == []
    assert not native.started.is_set()


@pytest.mark.parametrize("native", ["gdrive", "notion", "linear"], indirect=True)
async def test_live_search_keeps_only_asker_connected_authorized_sources_and_original_authority(
    native,
):
    base = vars(native.source)
    native.sources = [
        SimpleNamespace(**{**base, **change})
        for change in (
            {"namespace": "foreign"},
            {"credential_mode": "shared"},
            {"owner_subject": "other@example.test"},
            {"active": False},
            {"access": "shared"},
            {"kind": "recording"},
        )
    ] + [native.source]
    async with _request(native.auth):
        result = await live_search.search("org", ["allowed"], "question", top_k=2)
        assert result is not None
        assert len(native.resolutions) == len(result.contributions) == 1
        assert result.contributions[0].authority is native.authorities[0]
        assert all(hit.provider == native.source.kind for hit in result.hits)
        assert result.deadline == native.deadline
        assert await live_search.publish(result) is result
        assert result.fresh()
        assert native.events[:4] == ["subject", "sources", "latch", "resolve"]
        assert native.events.count("provider") == native.events.count("membership") == 1


@pytest.mark.parametrize(
    "project",
    [
        pytest.param({"type": "project", "slug_id": "123456789abc"}, id="slug-only"),
        pytest.param({"type": "project", "id": "invalid"}, id="invalid-id"),
    ],
)
async def test_linear_source_without_a_project_id_does_not_take_a_search_slot(
    native, monkeypatch, project
):
    monkeypatch.setattr(live_search.settings, "knowledge_live_search_max_sources", 1)
    ineligible = SimpleNamespace(
        **{
            **vars(native.source),
            "kind": "linear",
            "name": "ineligible",
            "source_id": "ineligible-source",
            "items": [project],
        }
    )
    native.sources = [ineligible, native.source]
    async with _request(native.auth):
        result = await live_search.search("org", ["allowed"], "question", top_k=2)
    assert result is not None and [hit.provider for hit in result.hits] == ["gdrive"]
    assert [resolved[2] for resolved in native.resolutions] == [native.source.source_id]


async def test_live_search_expiry_joins_the_started_native_call(native, monkeypatch):
    native.block = True
    monkeypatch.setattr(live_search.settings, "knowledge_live_search_timeout_s", 0.4)
    async with _request(native.auth) as bag:
        task = asyncio.create_task(live_search.search("org", ["allowed"], "question", top_k=2))
        await asyncio.wait_for(native.started.wait(), 1)
        assert await task is None
        assert task.done()
        assert native.started.is_set() and native.closed.is_set()
        assert bag.mirror_marked


async def test_final_response_publication_refuses_revoked_live_authority(native):
    sent = []

    async def app(scope, receive, send):
        result = await live_search.search("org", ["allowed"], "question", top_k=2)
        assert result is not None
        assert await live_search.publish(result) is result
        native.revoked = True
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"private bytes"})

    async def receive():
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    async with _request(native.auth, tail=False):
        with pytest.raises(request_tail.RequiredTailError):
            await request_tail.RequestTailMiddleware(app)({"type": "http"}, receive, send)
    assert native.events.count("authority") == 3
    assert native.revocation_seen
    assert sent == []


def _indexed():
    return {
        "memory": {"results": [], "term_leg": "empty", "abstain": True},
        "knowledge": {"results": []},
        "profile": {"results": []},
        "conversations": {"results": []},
    }


@pytest.fixture
def indexed(monkeypatch):
    from server.auth import fanout
    from server.memory.app.loom_search import handler
    from server.observability import capture_consent
    from server.settings import settings

    monkeypatch.setattr(settings, "knowledge_gaps_enabled", False)

    async def namespaces(*args):
        return ["allowed"], []

    async def nothing(*args, **kwargs):
        return None

    async def sections(**kwargs):
        return deepcopy(_indexed())

    monkeypatch.setattr(fanout, "namespaces_to_search", namespaces)
    monkeypatch.setattr(handler, "repo_namespace_in_scope", nothing)
    monkeypatch.setattr(handler, "prepare_tracker_search", nothing)
    monkeypatch.setattr(capture_consent, "narrow_to", nothing)
    monkeypatch.setattr(handler, "search_sections", sections)
    return handler


async def test_delivered_live_answer_prevents_an_otherwise_recorded_gap(
    native, indexed, monkeypatch
):
    from server.knowledge.app import gaps
    from server.settings import settings

    misses = []
    monkeypatch.setattr(settings, "knowledge_gaps_enabled", True)
    monkeypatch.setattr(gaps, "reads_whole_namespace", lambda: True)
    monkeypatch.setattr(gaps, "record_miss", lambda **kwargs: misses.append(kwargs))
    request = SearchInput(org="org", namespace="allowed", query="question", top_k=2, live=True)
    indexed._record_gap_miss(request, _indexed(), "")
    assert len(misses) == 1
    async with _request(native.auth):
        output = await indexed.handle_search(request)
    assert output.live is not None and output.live.results[0].id == "private-id"
    assert output.memory == _indexed()["memory"]
    assert len(misses) == 1


async def test_live_mcp_output_protects_the_sdk_before_automatic_capture(
    native, indexed, tmp_path, monkeypatch
):
    import httpx
    from loom.session_protection import AutomaticCaptureSuppressed, SessionProtection
    from loom.transport import Transport

    from server.memory.app.served_reads import search_query_keys
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.mcp_outcome import _search_answer

    request = SearchInput(org="org", namespace="allowed", query="question", top_k=2, live=True)
    call = SimpleNamespace(
        op=OPERATIONS_BY_NAME["search.query"],
        arguments={"query": "question", "top_k": 2},
        rl_ns="allowed",
        mcp_session_id="",
        request_id="req-live",
    )
    family = SessionProtection.create(base=tmp_path / "protection")
    assert not family.protected
    async with _request(native.auth):
        output = await indexed.handle_search(request)
        answer = _search_answer(call, output)
    assert output.live is not None
    assert search_query_keys(request, output) == []
    assert json.loads(answer["content"][0]["text"]) == {"mirrored": True}
    assert answer["mirrored"] is answer["structuredContent"]["mirrored"] is True
    assert answer["structuredContent"]["live"] == output.model_dump()["live"]
    rendered = answer["content"][1]["text"]
    for field in ("title", "url", "content"):
        assert getattr(output.live.results[0], field) in rendered

    envelope = {"jsonrpc": "2.0", "id": 1, "result": answer}
    dispatched = []

    def respond(actual):
        dispatched.append(actual.url.path)
        return httpx.Response(200, json=envelope if actual.url.path == "/mcp" else {"ok": True})

    # Environment proxy mounts must not bypass the mock transport.
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("no_proxy", "*")
    transport = Transport("http://inert.invalid", session_protection=family)
    transport._client._transport = httpx.MockTransport(respond)
    try:
        with family.automatic():
            observed = await transport.post("/mcp", {"method": "tools/call"})
            assert observed == envelope
            assert family.protected
            with pytest.raises(AutomaticCaptureSuppressed):
                await transport.post("/v1/memory.set", {"value": "automatic"})
        assert dispatched == ["/mcp"]
        assert await transport.post("/v1/memory.set", {"value": "explicit"}) == {"ok": True}
        assert dispatched == ["/mcp", "/v1/memory.set"]
        assert SessionProtection.open(family.pointer()).protected
        directory = family.base / family.id
        assert sorted(path.name for path in directory.iterdir()) == ["root.json", "state"]
        assert json.loads((directory / "root.json").read_bytes()) == {"id": family.id, "version": 1}
        assert (directory / "state").read_bytes() == b"0\n1\n"
    finally:
        await transport.close()


@pytest.mark.parametrize("outcome", ["indexed_failure", "caller_cancel"])
async def test_handler_cancels_and_joins_started_live_work(native, indexed, monkeypatch, outcome):
    native.block = True

    async def sections(**kwargs):
        await native.started.wait()
        if outcome == "indexed_failure":
            raise ValueError("indexed failed")
        await asyncio.Event().wait()

    monkeypatch.setattr(indexed, "search_sections", sections)
    request = SearchInput(org="org", namespace="allowed", query="question", top_k=2, live=True)
    async with _request(native.auth):
        task = asyncio.create_task(indexed.handle_search(request))
        await asyncio.wait_for(native.started.wait(), 1)
        if outcome == "caller_cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            with pytest.raises(ValueError, match="indexed failed"):
                await task
        assert task.done() and native.closed.is_set()


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"live": True, "tags": ["tag"]},
        {"live": True, "page": "page"},
        # A live hit is undated: a date window leaves it out.
        {"live": True, "since": datetime(2026, 11, 2, tzinfo=UTC)},
        {"live": True, "until": datetime(2026, 11, 9, tzinfo=UTC)},
    ],
)
async def test_default_filtered_and_page_calls_do_not_start_live_work(native, indexed, options):
    request = SearchInput(org="org", namespace="allowed", query="question", top_k=2, **options)
    async with _request(native.auth):
        output = await indexed.handle_search(request)
    assert output.live is None
    assert native.events == []
    assert not native.started.is_set()


@pytest.mark.parametrize(
    ("second_times_out", "coarse_loop_clock"),
    [(False, False), (True, False), (True, True)],
)
async def test_live_search_rebalances_quota_and_publishes_earlier_hits(
    native, indexed, monkeypatch, second_times_out, coarse_loop_clock
):
    source_two = SimpleNamespace(
        **{
            **vars(native.source),
            "name": "workspace",
            "source_id": "second-source",
            "kind": "notion",
        }
    )
    native.sources.append(source_two)
    native.registrations[source_two.namespace, source_two.name, source_two.source_id] = source_two
    native.hits[source_two.source_id] = [
        live_search.live_provider_search.LiveProviderHit(
            f"hit-2-{i}", f"Second {i}", f"https://notion.so/{i}", "notion", "second"
        )
        for i in range(3)
    ]
    seen_top_k = []
    second_started = asyncio.Event()
    second_closed = asyncio.Event()
    expired_before_deadline = []

    async def two_source_search(source, access, query, *, top_k, deadline):
        assert access is native.access and query == "question"
        assert deadline < native.deadline
        seen_top_k.append((source.source_id, top_k))
        if source is source_two:
            second_started.set()
            loop = asyncio.get_running_loop()
            original_loop_time = loop.time
            if coarse_loop_clock:

                def coarse_loop_time():
                    return original_loop_time() + 0.1

                loop.time = coarse_loop_time
            try:
                if second_times_out:
                    await asyncio.Event().wait()
            finally:
                if coarse_loop_clock:
                    expired_before_deadline.append(time.monotonic() < deadline)
                    loop.time = original_loop_time
                second_closed.set()
        return native.hits[source.source_id]

    if second_times_out:
        monkeypatch.setattr(live_search.settings, "knowledge_live_search_timeout_s", 0.5)
        revalidate = live_search.live_provider_search.revalidate

        async def delayed_revalidate(source, access, hit, *, deadline):
            assert second_closed.is_set()
            await asyncio.sleep(0.04)
            return await revalidate(source, access, hit, deadline=deadline)

        monkeypatch.setattr(live_search.live_provider_search, "revalidate", delayed_revalidate)

    monkeypatch.setattr(live_search.live_provider_search, "search", two_source_search)
    request = SearchInput(org="org", namespace="allowed", query="question", top_k=4, live=True)
    async with _request(native.auth):
        output = await indexed.handle_search(request)

    assert second_started.is_set() and second_closed.is_set()
    if coarse_loop_clock:
        assert expired_before_deadline == [True]
    assert seen_top_k == [("original-source", 2), ("second-source", 3)]
    assert output.live is not None
    expected = (
        ["private-id"] if second_times_out else ["private-id", "hit-2-0", "hit-2-1", "hit-2-2"]
    )
    assert [hit.id for hit in output.live.results] == expected


# --- named sources: `search(..., selection=[(namespace, name), ...])` ---

_BLOCK = object()


def _outcomes(result):
    return [(o.name, o.status, o.hits, o.reason) for o in result.outcomes]


@pytest.fixture
def named(native, monkeypatch):
    """Several scripted sources on the `native` request. `add(name, hits=n, **change)`
    registers one; `listed=False` keeps it out of the caller's connected registrations,
    so the leg reaches it by the point read. `answers[name]` is the hits a source
    returns, an exception it raises, or `_BLOCK` for one that never answers."""
    native.sources, native.registry, native.answers = [], {}, {}
    native.asked, native.point_reads, native.valid = [], [], True
    native.provider_calls = SimpleNamespace(started=0, closed=0)

    def add(name, *, hits=1, listed=True, **change):
        fields = {**vars(native.source), "name": name, "source_id": f"id-{name}"}
        source = SimpleNamespace(**{**fields, "worker_history": None, **change})
        if listed:
            native.sources.append(source)
        native.registry[(source.namespace, name)] = source
        native.answers[name] = [
            live_search.live_provider_search.LiveProviderHit(
                f"{name}-{n}", f"Title {name} {n}", f"https://drive.google.com/{name}/{n}", "gdrive"
            )
            for n in range(hits)
        ]
        return source

    class Authority:
        def __init__(self, source):
            self.source = source

        async def run(self, callback):
            return await callback(native.access)

    async def get_source(org, namespace, name):
        native.events.append("point")
        native.point_reads.append((org, namespace, name))
        source = native.registry.get((namespace, name))
        if isinstance(source, Exception):
            raise source
        return source if source is not None and source.active else None

    async def resolve(org, namespace, name, *, deadline, expected_source_id):
        native.events.append("resolve")
        source = native.registry[(namespace, name)]
        assert expected_source_id == source.source_id
        native.deadline = deadline
        return Authority(source)

    async def search(selected, access, query, *, top_k, deadline):
        native.events.append("provider")
        native.asked.append((selected.name, query, top_k))
        answer = native.answers[selected.name]
        native.provider_calls.started += 1
        try:
            if answer is _BLOCK:
                await asyncio.Event().wait()
            if isinstance(answer, Exception):
                raise answer
            return list(answer)
        finally:
            native.provider_calls.closed += 1

    async def revalidate(selected, access, hit, *, deadline):
        return native.valid

    monkeypatch.setattr(live_search.source_store, "get_source", get_source)
    monkeypatch.setattr(live_search.connected_accounts, "resolve", resolve)
    monkeypatch.setattr(live_search.live_provider_search, "search", search)
    monkeypatch.setattr(live_search.live_provider_search, "revalidate", revalidate)
    native.add = add
    return native


async def _named_search(names, *, top_k=10, query="question"):
    return await live_search.search(
        "org", ["allowed"], query, top_k=top_k, selection=[("allowed", n) for n in names]
    )


async def test_named_sources_are_searched_in_the_order_given(named):
    """Fails when the leg sorts the names or searches a source nobody named."""
    for name in ("alpha", "mid", "zeta", "unnamed"):
        named.add(name)
    async with _request(named.auth):
        result = await _named_search(["zeta", "alpha", "mid"])
        assert [asked[0] for asked in named.asked] == ["zeta", "alpha", "mid"]
        assert _outcomes(result) == [
            ("zeta", "searched", 1, ""),
            ("alpha", "searched", 1, ""),
            ("mid", "searched", 1, ""),
        ]
        assert [part.named for part in result.contributions] == [
            ("allowed", "zeta"),
            ("allowed", "alpha"),
            ("allowed", "mid"),
        ]
        assert [hit.id for hit in result.hits] == ["zeta-0", "alpha-0", "mid-0"]
        assert result.reason == "" and await live_search.publish(result) is result
        assert len(result.hits) == 3 and result.fresh()


async def test_a_first_source_that_fills_the_budget_leaves_the_second_cut_off(named):
    named.add("first", hits=2)
    named.add("second")
    named.add("empty", hits=0)
    async with _request(named.auth):
        result = await _named_search(["first", "second"], top_k=2)
        assert _outcomes(result) == [("first", "searched", 2, ""), ("second", "cut_off", 0, "hits")]
        assert [asked[0] for asked in named.asked] == ["first"]
        # A source that answers with nothing is searched, and spends none of the budget.
        result = await _named_search(["empty", "first", "second"], top_k=2)
        assert _outcomes(result) == [
            ("empty", "searched", 0, ""),
            ("first", "searched", 2, ""),
            ("second", "cut_off", 0, "hits"),
        ]


async def test_a_missing_name_and_an_unread_namespace_answer_alike(named):
    """Fails on any differing field: an unread namespace must not say whether it holds
    the name."""
    named.add("hidden", namespace="foreign")
    named.add("unlisted-hidden", namespace="foreign", listed=False)
    selection = [
        ("allowed", "absent"),
        ("foreign", "hidden"),
        ("foreign", "unlisted-hidden"),
        ("foreign", "absent"),
        ("@me", "absent"),  # refused for a caller that is no end user: unread
    ]
    async with _request(named.auth):
        result = await live_search.search(
            "org", ["allowed"], "question", top_k=2, selection=selection
        )
    assert [(o.namespace, o.name) for o in result.outcomes] == selection
    assert {(o.status, o.hits, o.reason) for o in result.outcomes} == {("not_found", 0, "")}
    # Only the namespace the request reads is looked into.
    assert named.point_reads == [("org", "allowed", "absent")]
    assert named.asked == [] and result.contributions == ()


async def test_a_source_the_caller_can_list_but_not_search_is_skipped_with_kind_or_owner(named):
    named.add("crawl", listed=False, kind="web", credential_mode="crawl")
    named.add("assigned", listed=False, credential_mode="worker", worker_subject="sa:worker")
    named.add("registered", listed=False, kind="mcp", worker_history=object())
    named.add("theirs", listed=False, owner_subject="other@example.test")
    named.add("removed", listed=False, active=False)
    async with _request(named.auth):
        result = await _named_search(["crawl", "assigned", "registered", "theirs", "removed"])
    assert _outcomes(result) == [
        ("crawl", "skipped", 0, "kind"),
        ("assigned", "skipped", 0, "kind"),
        ("registered", "skipped", 0, "kind"),
        ("theirs", "skipped", 0, "owner"),
        ("removed", "not_found", 0, ""),
    ]
    assert named.asked == [] and len(named.point_reads) == 5


async def test_each_skip_predicate_has_its_reason(named, monkeypatch):
    monkeypatch.setattr(live_search.settings, "knowledge_live_search_max_sources", 1)
    named.add("inactive", active=False)
    named.add("shared-credential", credential_mode="shared")
    named.add("not-mirrored", access="namespace")
    named.add("recording", kind="recording")
    named.add("linear-without-project", kind="linear", items=[{"type": "project", "id": "x"}])
    named.add("searchable")
    named.add("past-the-ceiling")
    async with _request(named.auth):
        result = await _named_search([source.name for source in named.sources])
    assert _outcomes(result) == [
        ("inactive", "skipped", 0, "inactive"),
        ("shared-credential", "skipped", 0, "inactive"),
        ("not-mirrored", "skipped", 0, "kind"),
        ("recording", "skipped", 0, "kind"),
        ("linear-without-project", "skipped", 0, "kind"),
        ("searchable", "searched", 1, ""),
        ("past-the-ceiling", "skipped", 0, "limit"),
    ]
    # Every one is the caller's registration: none costs a point read.
    assert named.point_reads == [] and [asked[0] for asked in named.asked] == ["searchable"]


async def test_one_failing_provider_is_unavailable_and_the_next_source_is_searched(named):
    named.add("broken")
    named.add("unreadable", listed=False)
    named.add("next")
    named.answers["broken"] = RuntimeError("provider detail")
    named.registry[("allowed", "unreadable")] = RuntimeError("store detail")
    async with _request(named.auth):
        result = await _named_search(["broken", "unreadable", "next"])
        assert _outcomes(result) == [
            ("broken", "unavailable", 0, ""),
            ("unreadable", "unavailable", 0, ""),
            ("next", "searched", 1, ""),
        ]
        assert [hit.id for hit in result.hits] == ["next-0"]
        assert await live_search.publish(result) is result and len(result.hits) == 1


@pytest.mark.parametrize(
    ("refused", "reason"),
    [
        ({"bag": False}, "not_served"),
        ({"tail": False}, "not_served"),
        ({"protected": False}, "not_declared"),
        ({"protected": False, "tail": False}, "not_served"),
        ({"protected": False, "bag": False}, "not_served"),
        ({"setting": "knowledge_mirrored_sources_enabled"}, "not_served"),
        ({"setting": "auth_required"}, "not_served"),
        ({"setting": "knowledge_mirrored_sources_enabled", "protected": False}, "not_served"),
        ({"org": "other"}, "not_served"),
        ({"query": "q" * 1001}, "not_served"),
        ({"anonymous": True}, "not_served"),
        ({"answer_token": True}, "not_served"),
        ({"answer_token": True, "protected": False}, "not_served"),
    ],
)
async def test_refused_gates_answer_unavailable_with_the_request_reason_and_read_no_store(
    named, monkeypatch, refused, reason
):
    """Fails when a store fake is called, when the request is marked, or when two
    refusing gates answer `not_declared`."""
    named.add("first")
    named.add("second", namespace="foreign")
    if "setting" in refused:
        monkeypatch.setattr(live_search.settings, refused["setting"], False)
    auth = None if refused.get("anonymous") else named.auth
    if refused.get("answer_token"):
        # An assistant answer token that does not mirror. Its promise is a claim of the
        # token, not the request's header, so the case sets it there: with the promise
        # kept, the mirror gate is the only one that refuses.
        auth = replace(
            named.auth,
            token_id="assistant-answer-1",
            answer_mirrors=False,
            session_protection=refused.get("protected", True),
        )
        assert live_search.is_answer_token(auth)
        assert protected_for(auth) is refused.get("protected", True)
    async with _request(
        auth,
        bag=refused.get("bag", True),
        tail=refused.get("tail", True),
        protected=refused.get("protected", True),
    ) as bag:
        result = await live_search.search(
            refused.get("org", "org"),
            ["allowed"],
            refused.get("query", "question"),
            top_k=2,
            selection=[("allowed", "first"), ("allowed", "absent"), ("foreign", "second")],
        )
        assert not bag.mirror_marked and not request_work.http_mirror_marked()
        assert await live_search.publish(result) is result
    assert [(o.namespace, o.name, o.status, o.hits, o.reason) for o in result.outcomes] == [
        ("allowed", "first", "unavailable", 0, ""),
        ("allowed", "absent", "unavailable", 0, ""),
        ("foreign", "second", "unavailable", 0, ""),
    ]
    assert result.reason == reason and result.contributions == ()
    assert named.events == [] and named.point_reads == [] and named.asked == []


@pytest.mark.parametrize("failure", ["owner_bound", "other_org", "admission"])
async def test_a_failed_shared_read_answers_every_source_unavailable(named, monkeypatch, failure):
    from server.core.errors import SessionProtectionRequiredError

    named.add("first")

    async def owner_bound(org, subject):
        raise RuntimeError("connected_source_owner_bound")

    async def other_org(auth):
        return "other", "canonical@example.test"

    async def refuse(auth):
        raise SessionProtectionRequiredError()

    if failure == "owner_bound":
        monkeypatch.setattr(live_search.source_store, "connected_sources", owner_bound)
    elif failure == "other_org":
        monkeypatch.setattr(live_search.connected_accounts, "own_subject", other_org)
    else:
        monkeypatch.setattr(live_search.session_admission, "require", refuse)
    async with _request(named.auth) as bag:
        result = await live_search.search(
            "org",
            ["allowed"],
            "question",
            top_k=2,
            selection=[("allowed", "first"), ("allowed", "absent"), ("foreign", "x")],
        )
        assert bag.mirror_marked
    assert [(o.status, o.hits, o.reason) for o in result.outcomes] == [("unavailable", 0, "")] * 3
    assert result.reason == "" and result.contributions == ()
    assert named.point_reads == [] and named.asked == []


@pytest_asyncio.fixture(loop_scope="function")
async def idle_clock(monkeypatch):
    """Loop time and the leg's clock move only while every task waits, so a deadline
    passes exactly when a source never answers, whatever the host's load."""
    from tests.unit.clock_fake import ManualClock, idle_time

    loop = asyncio.get_running_loop()
    with idle_time(loop, ManualClock(t=loop.time())) as clock, monkeypatch.context() as patch:
        patch.setattr(live_search.time, "monotonic", clock.monotonic)
        yield clock


@pytest.mark.asyncio(loop_scope="function")
async def test_a_time_cut_leaves_no_hit_and_marks_answered_sources_cut_off(named, idle_clock):
    limit = live_search.settings.knowledge_live_search_timeout_s
    named.add("answered", hits=2)
    named.add("stuck")
    named.add("unasked")
    named.add("theirs", listed=False, owner_subject="other@example.test")
    named.add("broken")
    named.answers["stuck"] = _BLOCK
    named.answers["broken"] = RuntimeError("provider detail")
    began = idle_clock.monotonic()
    async with _request(named.auth):
        result = await _named_search(["broken", "answered", "theirs", "absent", "stuck"])
        assert idle_clock.monotonic() - began == pytest.approx(limit)
        # What was settled before the cut keeps its word; what answered loses its hits.
        assert _outcomes(result) == [
            ("broken", "unavailable", 0, ""),
            ("answered", "cut_off", 0, "time"),
            ("theirs", "skipped", 0, "owner"),
            ("absent", "not_found", 0, ""),
            ("stuck", "cut_off", 0, "time"),
        ]
        assert result.contributions == () and result.hits == ()
        assert named.provider_calls.started == named.provider_calls.closed == 3
        assert await live_search.publish(result) is result
        # A recheck the deadline cuts reads the same, a source the budget left unasked too.
        result = await _named_search(["answered", "stuck", "unasked"], top_k=2)
        assert _outcomes(result) == [
            ("answered", "searched", 2, ""),
            ("stuck", "cut_off", 0, "hits"),
            ("unasked", "cut_off", 0, "hits"),
        ]
        idle_clock.advance(limit)
        assert await live_search.publish(result) is result
        assert _outcomes(result) == [
            ("answered", "cut_off", 0, "time"),
            ("stuck", "cut_off", 0, "time"),
            ("unasked", "cut_off", 0, "time"),
        ]
        assert result.hits == ()


async def test_a_failed_recheck_drops_the_hits_and_marks_the_searched_sources_unavailable(named):
    named.add("first")
    named.add("empty", hits=0)
    named.add("theirs", listed=False, owner_subject="other@example.test")
    async with _request(named.auth):
        result = await _named_search(["first", "empty", "theirs", "absent"])
        assert len(result.hits) == 1
        named.valid = False  # the hit left its source between the search and the answer
        assert await live_search.publish(result) is result
    assert result.contributions == () and result.hits == ()
    assert _outcomes(result) == [
        ("first", "unavailable", 0, ""),
        ("empty", "unavailable", 0, ""),
        ("theirs", "skipped", 0, "owner"),
        ("absent", "not_found", 0, ""),
    ]


async def test_no_selection_answers_as_before(named):
    """A call that names no source still answers None where it did, and takes the
    caller's registrations in the registry's order."""
    async with _request(named.auth):
        assert await live_search.search("org", ["allowed"], "question", top_k=2) is None
        named.add("zeta")
        named.add("alpha")
        named.answers["zeta"] = RuntimeError("provider detail")
        # One failing source still costs an unnamed search its whole section.
        assert await live_search.search("org", ["allowed"], "question", top_k=2) is None
        named.answers["zeta"] = []
        result = await live_search.search("org", ["allowed"], "question", top_k=2)
        assert result is not None and result.outcomes is None and result.reason == ""
        assert [part.named for part in result.contributions] == [None]
        assert [hit.id for hit in result.hits] == ["alpha-0"]
        assert named.point_reads == []
    async with _request(named.auth, protected=False):
        assert await live_search.search("org", ["allowed"], "question", top_k=2) is None


@pytest.mark.asyncio(loop_scope="function")
async def test_fifty_requests_with_one_source_that_never_answers(named, idle_clock):
    """Fails when a request does not answer at the deadline, when a result list is not
    empty, when a task is left running, or when a request holds another's hits."""
    named.add("first")
    named.add("stuck")
    named.add("third")
    named.answers["stuck"] = _BLOCK
    before = set(asyncio.all_tasks())
    began = idle_clock.monotonic()

    async def one(n):
        async with _request(named.auth):
            return await _named_search(["first", "stuck", "third"], query=f"question {n}")

    results = await asyncio.gather(*(asyncio.create_task(one(n)) for n in range(50)))
    assert idle_clock.monotonic() - began == pytest.approx(
        live_search.settings.knowledge_live_search_timeout_s
    )
    for result in results:
        assert result.contributions == () and result.hits == ()
        assert _outcomes(result) == [
            ("first", "cut_off", 0, "time"),
            ("stuck", "cut_off", 0, "time"),
            ("third", "cut_off", 0, "time"),
        ]
    # Each request asked its own first and second source once, and no third.
    assert sorted(named.asked) == sorted(
        (name, f"question {n}", top_k)
        for n in range(50)
        for name, top_k in (("first", 10), ("stuck", 9))
    )
    assert named.provider_calls.started == named.provider_calls.closed == 100
    assert asyncio.all_tasks() - before == set()
