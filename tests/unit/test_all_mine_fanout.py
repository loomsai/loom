"""What a namespace_scope=all_mine search reads: the single user's own
namespaces when auth is off, at most `memory_search_fanout_max_namespaces`
of the caller's namespaces (memory search names the rest), and
always the namespace the call addressed."""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Iterator
from typing import Any

import pytest

import server.auth.context as ctx
import server.auth.fanout as fanout_mod
import server.identity.app.namespace_kinds as nk
import server.identity.app.namespace_visibility as nv
from server.auth.fanout import Fanout, namespaces_to_search
from server.auth.jwt import AuthInfo
from server.core.read_envelope import fanout_coverage
from server.core.vectors.private_first import private_first_passes
from server.knowledge.api.models_knowledge import KnowledgeSearchInput
from server.knowledge.app import knowledge_search
from server.knowledge.app.search import ChunkHit
from server.operations.base import Role
from server.settings import settings
from server.transport import mcp_call, mcp_tools
from tests.unit.test_mcp_lean_results import PAYLOAD as SEARCH_PAYLOAD

ORG = "dev"


@pytest.fixture
def grants(monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, list[str]]]:
    """Grant rows by subject, served by a fake ClickHouse client."""
    by_subject: dict[str, list[str]] = {}

    class _Client:
        async def query_all(self, sql, params=None):
            if "namespace_grants" not in sql:
                return []
            subjects = (params or {}).get("subs", [])
            return [{"namespace": ns} for s in subjects for ns in by_subject.get(s, [])]

        async def query_one(self, sql, params=None):
            return None

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Client())
    nk.reset_cache()
    yield by_subject
    ctx.set_current_auth(None)


def _flat(*namespaces: str) -> AuthInfo:
    return AuthInfo(
        subject="alice",
        org=ORG,
        namespaces=namespaces,
        roles=(Role.WRITER,),
        is_service_account=False,
    )


def _fanout() -> Fanout:
    return asyncio.run(fanout_mod.resolve_fanout(ORG))


def test_auth_off_fans_out_over_the_single_users_namespaces(
    grants: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_required", False)
    grants["you"] = ["local", "work"]
    assert _fanout().namespaces == ("local", "work")


def test_auth_on_without_a_token_reads_no_ones_grants(
    grants: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    grants["you"] = ["local", "work"]
    assert _fanout().namespaces == ()


def test_the_cap_keeps_private_namespaces_and_names_the_rest(
    grants: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _visibility(org: str, namespaces: list[str]) -> dict[str, str]:
        return {"a-team": "public", "b-team": "public"}

    monkeypatch.setattr(nv, "visibility_map", _visibility)
    monkeypatch.setattr(settings, "memory_search_fanout_max_namespaces", 2)
    ctx.set_current_auth(_flat("a-team", "alice", "b-team", "notes"))
    fanout = _fanout()
    assert fanout.split("zed") == (["zed", "alice", "notes"], ["a-team", "b-team"])
    # The addressed namespace takes no slot: the cap bounds the others.
    assert fanout.split("alice") == (["alice", "a-team", "notes"], ["b-team"])


def test_a_failed_visibility_lookup_cuts_in_plain_order(
    grants: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _unreadable(org: str, namespaces: list[str]) -> dict[str, str]:
        return {}

    monkeypatch.setattr(nv, "visibility_map", _unreadable)
    monkeypatch.setattr(settings, "memory_search_fanout_max_namespaces", 2)
    ctx.set_current_auth(_flat("a-team", "alice", "b-team"))
    assert _fanout().split("zed") == (["zed", "a-team", "alice"], ["b-team"])


def test_auth_off_applies_the_cap_too(
    grants: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _visibility(org: str, namespaces: list[str]) -> dict[str, str]:
        return {"alpha-team": "public", "local": "private"}

    monkeypatch.setattr(nv, "visibility_map", _visibility)
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(settings, "memory_search_fanout_max_namespaces", 1)
    grants["you"] = ["alpha-team", "local", "work"]
    assert _fanout().split("work") == (["work", "local"], ["alpha-team"])


def test_a_namespace_a_claim_repeats_is_read_once(
    grants: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_search_fanout_max_namespaces", 2)
    scoped = AuthInfo(
        subject="sa:bot",
        org=ORG,
        namespaces=("team", "team", "alice", "wiki"),
        roles=(),
        is_service_account=True,
        ns_roles=(("team", "viewer"), ("alice", "writer"), ("wiki", "viewer")),
    )
    ctx.set_current_auth(scoped)
    assert _fanout().split("zed") == (["zed", "team", "alice"], ["wiki"])


def test_the_cap_keeps_a_scoped_tokens_own_order(
    grants: dict[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_search_fanout_max_namespaces", 1)
    scoped = AuthInfo(
        subject="sa:bot",
        org=ORG,
        namespaces=("team", "alice"),
        roles=(),
        is_service_account=True,
        ns_roles=(("team", "viewer"), ("alice", "writer")),
    )
    ctx.set_current_auth(scoped)
    fanout = _fanout()
    assert fanout.ordered
    assert fanout.split("zed") == (["zed", "team"], ["alice"])


def test_the_addressed_namespace_always_leads() -> None:
    fanout = Fanout(org=ORG, namespaces=("team", "mine", "wiki"), cap=32)
    assert fanout.split("mine") == (["mine", "team", "wiki"], [])
    assert fanout.split("other") == (["other", "team", "mine", "wiki"], [])
    assert Fanout(org=ORG, namespaces=(), cap=32).split("mine") == (["mine"], [])


def test_private_first_passes_put_the_addressed_namespace_first() -> None:
    def _passes(namespace: str, answer: dict[str, str]) -> tuple[list[str], list[str]] | None:
        return private_first_passes(namespace, ["team", "home", "wiki"], answer)

    visibility = {"home": "private", "team": "public", "wiki": "public"}
    assert _passes("team", visibility) == (["team", "home"], ["wiki"])
    assert _passes("team", {"team": "public", "wiki": "public"}) == (
        ["team", "home"],
        ["wiki"],
    ), "a namespace without an answer counts as private"
    assert _passes("team", {}) is None, "no answer: one flat pass"
    everyone = {"team": "public", "home": "public", "wiki": "public"}
    assert _passes("team", everyone) is None, "nothing private: one flat pass"


def test_namespaces_to_search_leads_with_the_addressed_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=("team", "mine", "wiki"), cap=1)

    monkeypatch.setattr(fanout_mod, "resolve_fanout", _fanout)
    assert asyncio.run(namespaces_to_search(ORG, "mine", "all_mine")) == (
        ["mine", "team"],
        ["wiki"],
    )
    assert asyncio.run(namespaces_to_search(ORG, "wiki", "all_mine")) == (
        ["wiki", "team"],
        ["mine"],
    )
    assert asyncio.run(namespaces_to_search(ORG, "mine", "this")) == (["mine"], [])
    assert asyncio.run(namespaces_to_search(ORG, "mine", None)) == (["mine"], [])


def test_knowledge_reads_an_addressed_public_namespace_in_the_first_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _visibility(org: str, namespaces: list[str]) -> dict[str, str]:
        return {"home": "private", "team": "public", "wiki": "public"}

    async def _search(namespaces: list[str]) -> list[tuple[str, list[ChunkHit]]]:
        read.append(namespaces)
        return [(ns, [ChunkHit(ns, f"{ns}.md", 0, "", [], distance=0.2)]) for ns in namespaces]

    read: list[list[str]] = []
    monkeypatch.setattr(nv, "visibility_map", _visibility)
    search = KnowledgeSearchInput(org=ORG, namespace="team", query="q", namespace_scope="all_mine")
    asyncio.run(knowledge_search._search_private_first(search, ["team", "home", "wiki"], _search))
    assert read == [["team", "home"]], "one statement for the first pass; the public one not needed"


def test_the_loom_search_text_names_the_unread_namespaces() -> None:
    def _text(names: list[str], more: int | None = None) -> str:
        payload = copy.deepcopy(SEARCH_PAYLOAD)
        payload["coverage"] = fanout_coverage("memory", unread=names, hits=1).model_dump(
            mode="json"
        )
        if more:
            payload["coverage"]["legs"][0].update(reason="fanout_limit", namespaces_more=more)
        answer = mcp_tools.search_answer(payload, {"query": "q"}, "local")
        return str(answer["content"][0]["text"])

    assert "Not read: work, home; name one to search it." in _text(["work", "home"]).splitlines()
    eight = [f"ns-{i}" for i in range(8)]
    assert "Not read: ns-0, ns-1, ns-2, ns-3, ns-4 (+3 more); name one to search it." in _text(
        eight
    )
    # The summary view cut the names a long list held to a count.
    assert "Not read: ns-0 (+9 more); name one to search it." in _text(["ns-0"], 9)
    assert "Not read: 9 namespaces; name one to search it." in _text([], 9)
    assert "Not read" not in _text([])


def test_the_unread_count_of_legs_with_different_names_is_a_floor() -> None:
    """Fails when the line adds up or takes the largest of counts that legs reading
    different names left, as if it were exact: names one leg's count stands for may be
    names another leg lists. Legs that left the same names keep the exact count."""

    def _text(*legs: tuple[str, list[str], int]) -> str:
        payload = copy.deepcopy(SEARCH_PAYLOAD)
        payload["coverage"] = {
            "complete": False,
            "summary": "",
            "legs": [
                {
                    "leg": leg,
                    "state": "partial",
                    "reason": "fanout_limit",
                    "namespaces": names,
                    "namespaces_more": more or None,
                }
                for leg, names, more in legs
            ],
        }
        answer = mcp_tools.search_answer(payload, {"query": "q"}, "local")
        return str(answer["content"][0]["text"])

    fanned = ("memory", ["ns-0"], 9)
    assert "Not read: ns-0, docs-a (at least 8 more); name one to search it." in _text(
        fanned, ("knowledge", ["docs-a"], 0)
    )
    assert "Not read: ns-0 (+9 more); name one to search it." in _text(
        fanned, ("profile", ["ns-0"], 9)
    )
    assert "Not read: at least 9 namespaces; name one to search it." in _text(
        ("memory", [], 9), ("knowledge", [], 4)
    )
    assert "Not read: ns-0, docs-a; name one to search it." in _text(
        ("memory", ["ns-0"], 0), ("knowledge", ["docs-a"], 0)
    )


def test_the_request_memo_keeps_every_fanout_it_resolved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when resolving a fan-out of another cap or kinds evicts the one resolved
    before it, so a search's sections, which run as tasks after its plan resolved the
    memory and the knowledge fan-outs, read the caller's grants again; or when a task's
    read reaches the request that started it."""
    from types import SimpleNamespace

    reads: list[str | None] = []

    async def _mine(org: str, subject: str | None = None) -> list[str]:
        return ["home", "team"]

    async def _kinds(org: str, readable: list[str], kinds: str | None) -> list[str]:
        reads.append(kinds)
        return readable

    monkeypatch.setattr(ctx, "resolve_my_namespaces", _mine)
    monkeypatch.setattr(fanout_mod, "directory", lambda: SimpleNamespace(fanout_namespaces=_kinds))

    async def request() -> None:
        ctx.set_current_auth(_flat("home", "team"))
        await fanout_mod.resolve_fanout(ORG)
        await fanout_mod.resolve_fanout(ORG, 8, "collection")
        # a section's read, after the plan's
        await asyncio.create_task(fanout_mod.resolve_fanout(ORG))
        await asyncio.create_task(fanout_mod.resolve_fanout(ORG, 3))
        await fanout_mod.resolve_fanout(ORG, 3)

    asyncio.run(request())
    # The memory, the knowledge and the task's own fan-outs; the task's own once more,
    # since its read stays in the task.
    assert reads == [None, "collection", None, None]


def test_an_unaddressed_search_starts_at_home_even_past_the_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=("aaa-team", "alice"), cap=1)

    monkeypatch.setattr(fanout_mod, "resolve_fanout", _fanout)
    arguments = {"org": ORG, "namespace": "aaa-team", "namespace_scope": "all_mine"}
    asyncio.run(mcp_call._address_home(arguments, _flat("*")))
    assert arguments["namespace"] == "alice"


def test_a_padded_org_reads_that_orgs_fanout_for_the_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gates read ` o ` as `o`, so the home is chosen from `o`'s fan-out."""
    asked: list[str] = []

    async def _fanout(org: str, *_: object) -> Fanout:
        asked.append(org)
        return Fanout(org=org, namespaces=("aaa-team", "alice") if org == ORG else (), cap=1)

    monkeypatch.setattr(fanout_mod, "resolve_fanout", _fanout)
    arguments = {"org": f" {ORG} ", "namespace": "aaa-team", "namespace_scope": "all_mine"}
    asyncio.run(mcp_call._address_home(arguments, _flat("*")))
    assert (asked, arguments["namespace"]) == ([ORG], "alice")


def test_the_conversation_search_reads_the_same_namespaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import datetime

    from server.knowledge.api.models_conversations import ConversationSearchInput
    from server.knowledge.app import conversations, session_search
    from server.knowledge.domain.session_refs import SessionHit

    async def _fanout(org: str, *_: object) -> Fanout:
        return Fanout(org=org, namespaces=("work", "home"), cap=1)

    read: list[list[str]] = []

    async def _search(q: Any) -> Any:
        read.append(list(q.namespaces))
        hits = [
            SessionHit(
                namespace=ns,
                session_id="t",
                msg_id=ns,
                content_hash=1,
                said="user",
                ts=datetime(2026, 1, {"local": 1, "work": 2}[ns]),
                writer="",
                source="conversation",
                match="lexical",
                turn=1,
            )
            for ns in reversed(q.namespaces)
        ]
        return session_search.SessionPage(hits=hits)

    monkeypatch.setattr(fanout_mod, "resolve_fanout", _fanout)
    monkeypatch.setattr(session_search, "search", _search)
    search = ConversationSearchInput(org=ORG, namespace="local", agent="a", query="in")
    out = asyncio.run(conversations.handle_conversation_search(search, deletable=False))
    assert read == [["local", "work"]], "every namespace in one search"
    # a hit names its namespace only when it is not the addressed one
    assert [(h.namespace, h.msg_id) for h in out.hits] == [("work", "work"), ("", "local")]
    assert out.coverage is not None
    [leg] = out.coverage.legs
    assert (leg.leg, leg.state, leg.reason, leg.namespaces) == (
        "conversations",
        "partial",
        "fanout_limit",
        ["home"],
    )
    assert "namespaces_skipped" not in out.model_dump()


def test_private_first_reads_the_public_pass_only_when_the_private_one_misses() -> None:
    from contextlib import nullcontext
    from types import SimpleNamespace

    from server.core.vectors.private_first import each, search_private_first

    passes: list[list[str]] = []

    def _searcher(distance: float) -> Any:
        async def _search(namespaces: list[str]) -> list[tuple[str, list[Any]]]:
            passes.append(namespaces)
            return [(ns, [SimpleNamespace(distance=distance)]) for ns in namespaces]

        return _search

    async def _visibility(namespaces: list[str]) -> dict[str, str]:
        return {"home": "private", "wiki": "public"}

    async def _run(search: Any) -> list[tuple[str, list[Any]]]:
        return await search_private_first(
            "home",
            ["home", "wiki"],
            search,
            visibility=_visibility,
            threshold=0.5,
            span=lambda **_k: nullcontext(),
        )

    asyncio.run(_run(_searcher(0.1)))  # a close private hit: the public pass is skipped
    assert passes == [["home"]]
    passes.clear()
    asyncio.run(_run(_searcher(0.9)))  # nothing close: the public pass follows
    assert passes == [["home"], ["wiki"]]

    async def _one(ns: str) -> tuple[str, list[Any]]:
        return ns, [SimpleNamespace(distance=0.0)]

    assert [ns for ns, _ in asyncio.run(each(_one)(["a", "b"]))] == ["a", "b"]
