"""code.diagram kind=service: a repository group's members and the contract edges between
them (`service_graph` in `server/code/domain/diagram.py`, `server/code/app/diagram/
service.py`), the group's refusals before any read, and the process cache a second
identical call is served from, with the group authorized on every call. The goldens
`tests/fixtures/code_diagram/service_*.mmd` are drawn by `service_graph` from the
fixture graphs and compared by `tests/unit/test_code_mermaid.py`."""

from __future__ import annotations

import asyncio
import contextvars
import re
from datetime import UTC, datetime
from itertools import permutations
from pathlib import Path
from typing import Any

import pytest

from server.code.api.models_diagram import CodeDiagramInput, CodeDiagramOutput
from server.code.app import groups, repos
from server.code.app.diagram import handler as h
from server.code.app.diagram import service
from server.code.domain.contracts import ContractEdge
from server.code.domain.diagram import (
    MAX_EDGES_TOP,
    REPLY_CAUSES,
    REPLY_TIERS,
    service_graph,
    summary_for,
)
from server.code.domain.index.compiler_tiers import WATERMARK_KEYS
from server.code.domain.index.epistemic import (
    CAUSE_CONTRACT_MATCH,
    CAUSE_DEPLOYMENT_UNKNOWN,
    CAUSE_TRUNCATED,
)
from server.code.domain.mermaid import MEdge, check_flowchart
from server.code.domain.repo_groups import GroupRecord, refusal_text
from server.code.domain.scope import apply_code_scope, set_code_scope
from server.code.store import repo_groups as group_store
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.observability import degradations
from server.settings import settings

ORG = "acme"
API, WEB, BILLING = "code-api", "code-web", "code-billing"
MEMBERS = (API, WEB, BILLING)
GOLDENS = Path(__file__).resolve().parents[1] / "fixtures" / "code_diagram"
KINDS = ("http_route", "idl", "package_export")


def _edge(
    src: str, dst: str, kind: str = "http_route", count: int = 1, key: str = ""
) -> ContractEdge:
    return ContractEdge(src, dst, kind, key or f"{kind}:{src}->{dst}", count)  # type: ignore[arg-type]


def _graph(edges: list[ContractEdge], members=MEMBERS, *, lead=API, max_nodes=60, max_edges=120):
    return service_graph(
        edges,
        list(members),
        group="platform",
        lead=lead,
        max_nodes=max_nodes,
        max_edges=max_edges,
    )


# The five (consumer, provider, kind) edges of a three-member group; the web client calls
# two routes of the API, summed on one edge.
FIVE = [
    _edge(WEB, API, count=3, key="GET /v1/orders/{}"),
    _edge(WEB, API, count=2, key="POST /v1/orders"),
    _edge(BILLING, API, "idl", 4),
    _edge(WEB, BILLING, "package_export", 6),
    _edge(API, BILLING),
    _edge(BILLING, WEB, count=2),
]


# ---- the graph ------------------------------------------------------------------------


def test_the_summary_counts_repositories_and_contract_edges_as_a_lower_bound():
    graph = _graph(FIVE)
    assert summary_for(graph) == (
        "Service diagram of platform: 3 repositories, 5 contract edges (a lower bound)."
    )
    assert (graph.epistemic, graph.tier) == ("lower_bound", "contract")
    assert graph.causes == [CAUSE_CONTRACT_MATCH, CAUSE_DEPLOYMENT_UNKNOWN]
    assert not graph.truncated and graph.omitted_edges == 0


def test_edges_past_the_cap_name_the_lever_until_it_is_at_its_bound():
    every = [_edge(s, d, k) for s, d in permutations(MEMBERS, 2) for k in KINDS]
    graph = _graph(every[:-1], max_edges=5)
    assert summary_for(graph) == (
        "Service diagram of platform: 3 repositories, 5 contract edges (a lower bound); "
        "12 edges past the cap — raise max_edges (up to 400)."
    )
    assert graph.truncated and graph.omitted_edges == 12 and graph.causes[-1] == CAUSE_TRUNCATED

    wide = [f"code-{i:02d}" for i in range(16)]
    many = [_edge(s, d, k) for s, d in permutations(wide, 2) for k in KINDS]
    at_top = _graph(many, wide, lead=wide[0], max_nodes=16, max_edges=MAX_EDGES_TOP)
    assert len(at_top.edges) == MAX_EDGES_TOP
    assert summary_for(at_top).endswith(f"; {len(many) - MAX_EDGES_TOP} edges past the cap.")


def test_an_edge_runs_from_consumer_to_provider_dotted_and_labelled_with_its_sites():
    graph = _graph([*FIVE, _edge(API, WEB, "grpc_stream", 1_234)])
    # the strongest first: the unknown kind, labelled as stored, then the package edge, then
    # the two routes summed
    assert graph.edges[:3] == [
        MEdge(API, WEB, "grpc_stream 1,234", "dotted"),
        MEdge(WEB, BILLING, "package 6", "dotted"),
        MEdge(WEB, API, "HTTP 5", "dotted"),
    ]
    assert MEdge(BILLING, API, "IDL 4", "dotted") in graph.edges
    assert {e.style for e in graph.edges} == {"dotted"}


def test_the_requests_namespace_is_touched_and_drawn_first():
    # the API holds the fewest sites (10), the web client and billing 13 each
    graph = _graph(FIVE, lead=API)
    assert [(n.key, n.cls) for n in graph.nodes] == [(API, "touched"), (BILLING, ""), (WEB, "")]
    # a repository node carries neither path nor line
    assert all(n.label == n.key and not n.path and not n.line for n in graph.nodes)
    # without one, members rank by the sites on their edges, then by name
    assert [n.key for n in _graph(FIVE, lead="").nodes] == [BILLING, WEB, API]


def test_members_past_max_nodes_fold_into_the_more_node():
    wide = [f"code-{i:02d}" for i in range(8)]
    ring = [_edge(wide[i], wide[(i + 1) % 8], count=8 - i) for i in range(8)]
    graph = _graph(ring, wide, lead=wide[0], max_nodes=5)
    assert [n.key for n in graph.nodes] == wide[:4] and graph.omitted_nodes == 4
    assert graph.mermaid_nodes()[-1].label == "4 more repositories not shown"
    # the edges with an end folded are counted, not drawn
    assert len(graph.edges) == 3 and graph.omitted_edges == 5
    assert summary_for(graph) == (
        "Service diagram of platform: 4 repositories, 3 contract edges (a lower bound); "
        "4 repositories not drawn — raise max_nodes to 8."
    )
    assert graph.truncated and graph.causes[-1] == CAUSE_TRUNCATED


def test_a_group_with_no_contract_between_its_members_says_how_to_read_them():
    graph = _graph([])
    assert summary_for(graph) == (
        "Service diagram of platform: 3 repositories, 0 contract edges (a lower bound); "
        "no contract between the members is indexed. Repositories indexed before contract "
        "facets need loom code backfill --contract-facets."
    )
    assert graph.tier == "" and graph.causes == [CAUSE_CONTRACT_MATCH, CAUSE_DEPLOYMENT_UNKNOWN]


def test_the_contract_causes_and_tier_are_reply_causes_and_tiers():
    assert {CAUSE_CONTRACT_MATCH, CAUSE_DEPLOYMENT_UNKNOWN} <= set(REPLY_CAUSES)
    assert "contract" in REPLY_TIERS
    every = [_edge(s, d, k) for s, d in permutations(MEMBERS, 2) for k in KINDS]
    graph = _graph(every, max_nodes=5, max_edges=5)
    assert set(graph.causes) <= set(REPLY_CAUSES) and graph.tier in REPLY_TIERS


@pytest.mark.parametrize("name", ["service_drawn.mmd", "service_folded.mmd"])
def test_the_service_goldens_draw_dotted_contract_edges_inside_the_subset(name: str):
    text = (GOLDENS / name).read_text(encoding="utf-8")
    assert check_flowchart(text) == []
    edges = [line for line in text.splitlines() if "->" in line]
    assert edges and all(
        re.fullmatch(r'n\d+ -\.->\|"(HTTP|IDL|package) \d+"\| n\d+', e) for e in edges
    )
    assert "class n" in text and "touched" in text


def test_two_contract_kinds_between_one_pair_are_two_labelled_edges():
    text = (GOLDENS / "service_drawn.mmd").read_text(encoding="utf-8")
    # n4 is the web client, n3 the API: its route calls and its IDL use are drawn apart
    assert [e for e in text.splitlines() if e.startswith("n4 ") and e.endswith(" n3")] == [
        'n4 -.->|"HTTP 9"| n3',
        'n4 -.->|"IDL 1"| n3',
    ]


# ---- the op ---------------------------------------------------------------------------


def _record(name: str, *members: str) -> GroupRecord:
    at = datetime(2026, 1, 1)
    return GroupRecord(
        org=ORG,
        repo_group=name,
        members=members,
        description="",
        created_at=at,
        updated_at=at,
        is_deleted=False,
        version=1,
    )


GROUPS = [
    _record("platform", API, WEB, BILLING),
    _record("mixed", API, WEB, "code-asked", "code-secret"),
]


class _Repo:
    """Each member's index state, read in one statement."""

    def __init__(self) -> None:
        when = datetime(2026, 1, 1, tzinfo=UTC)
        self.state = {
            m: {
                "git_head": {"value": c * 40, "detail": "", "updated_at": when},
                WATERMARK_KEYS[0]: {"value": c * 40, "detail": "", "updated_at": when},
            }
            for m, c in zip(MEMBERS, "abc", strict=True)
        }
        self.calls: list[str] = []

    async def all_state_many(self, pairs: list[tuple[str, str]]) -> dict[tuple[str, str], Any]:
        self.calls.append("all_state_many")
        return {(o, n): {k: dict(v) for k, v in self.state.get(n, {}).items()} for o, n in pairs}


@pytest.fixture
def env(monkeypatch):
    """The org's groups, a gate per member (`code-asked` request-only, `code-secret`
    hidden), a fake index and the contract-edge read; conftest empties the caches."""
    repo = _Repo()
    gates: dict[str, bool | None] = {API: True, WEB: True, BILLING: True}
    gates |= {"code-asked": False, "code-secret": None}
    reads: list[dict[str, Any]] = []
    traces: list[dict[str, Any]] = []
    built: dict[str, Any] = {"edges": list(FIVE), "during": None}

    async def groups_of_org(org: str, *, fresh: bool = False, ch: Any = None) -> list[Any]:
        return sorted(GROUPS, key=lambda g: g.repo_group) if org == ORG else []

    async def listing_gates(auth: Any, org: str, namespaces: Any = None) -> dict[str, Any]:
        return {ns: gates[ns] for ns in namespaces or () if ns in gates}

    async def scope_refusal(message: str, *a: Any) -> AuthInsufficientError:
        return AuthInsufficientError(message)

    async def contract_edges(org: str, members: list[str], *, limit: int) -> list[ContractEdge]:
        reads.append({"org": org, "members": members, "limit": limit})
        if built["during"] is not None:
            built["during"]()
        return list(built["edges"])

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(group_store, "groups_of_org", groups_of_org)
    monkeypatch.setattr(repos, "listing_gates", listing_gates)
    monkeypatch.setattr(groups, "scope_refusal", scope_refusal)
    monkeypatch.setattr(service, "contract_edges", contract_edges)
    monkeypatch.setattr(h, "CodeRepo", lambda: repo)
    monkeypatch.setattr(h, "DIAGRAM_CACHE", None)  # a service diagram never reaches it
    monkeypatch.setattr(h, "schedule_code_trace", lambda **k: traces.append(k))
    return {"repo": repo, "gates": gates, "reads": reads, "traces": traces, "built": built}


def _call(**body: Any) -> tuple[CodeDiagramOutput, list[str]]:
    """The reply and the request's degradation notes."""
    body = {"namespace": API, "kind": "service", "repo_group": "platform", **body}
    return _run(CodeDiagramInput(org=ORG, **body))


def _run(inp: CodeDiagramInput, scope: str = "") -> tuple[CodeDiagramOutput, list[str]]:
    """`_call` of a validated input, under the MCP connection's code scope naming
    `scope` of ORG when it is set."""

    async def main() -> tuple[CodeDiagramOutput, list[str]]:
        if scope:
            set_code_scope(f"{ORG}/{scope}")
        degradations.begin()
        out = await h.handle_code_diagram(inp)
        return out, degradations.current()

    return contextvars.copy_context().run(asyncio.run, main())


def _over_mcp(scope: str, **arguments: Any) -> CodeDiagramInput:
    """A service diagram as `tools/call` validates it: the connection's code scope
    fills an absent namespace before validation."""
    arguments = {"org": ORG, "kind": "service", "repo_group": "platform", **arguments}
    apply_code_scope("code.diagram", arguments, (ORG, scope))
    return CodeDiagramInput.model_validate(arguments)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"repo_group": ""}, "service needs repo_group"),
        ({"repo_group": "  "}, "service needs repo_group"),
        ({"kind": "module"}, "repo_group applies to kind service"),
        ({"kind": "calls", "name": "f"}, "repo_group applies to kind service"),
    ],
)
def test_each_request_the_service_kind_cannot_draw_is_refused(env, body, message):
    with pytest.raises(ValidationError, match=message):
        _call(**body)
    assert env["repo"].calls == [] and env["reads"] == []


def test_a_member_the_caller_cannot_read_is_refused_with_the_groups_wording_before_any_read(env):
    with pytest.raises(AuthInsufficientError) as caught:
        _call(repo_group="mixed")
    assert str(caught.value) == refusal_text("code.diagram", "read", "mixed", ["code-asked"], 1)
    assert str(caught.value).endswith("ask a maintainer of those repositories for access")
    assert caught.value.extra == {
        "repo_group": "mixed",
        "request_access": ["code-asked"],
        "hidden_members": 1,
    }
    assert env["repo"].calls == [] and env["reads"] == []


def test_an_unknown_group_and_a_namespace_outside_it_are_refused_before_any_read(env):
    with pytest.raises(NotFoundError, match="code.diagram: no repository group 'nope'"):
        _call(repo_group="nope")
    with pytest.raises(ValidationError) as caught:
        _call(namespace="code-other")
    assert str(caught.value) == (
        "code.diagram: namespace 'code-other' is not an indexed member of repository group "
        "'platform'; pass one of its members as namespace"
    )
    assert env["repo"].calls == [] and env["reads"] == []


def test_the_default_a_transport_filled_is_neither_refused_nor_highlighted(env):
    # Over HTTP the transport fills an absent namespace with the deployment's default code
    # namespace only after validation (`gates.with_target`); that one is outside the group.
    bare = CodeDiagramInput(org=ORG, kind="service", repo_group="platform")
    out, degraded = _run(bare.model_copy(update={"namespace": "code-docs"}))
    assert out.nodes == 3 and not any(n.touched for n in out.node_index) and degraded == []
    assert env["traces"][0]["ns"] == "code-docs"
    # another default highlights nothing either, so it is served the same entry
    assert _run(bare.model_copy(update={"namespace": "code-ops"}))[0].cached
    assert len(env["reads"]) == 1


def test_the_connections_code_scope_is_highlighted_only_when_it_is_a_member(env):
    # A checkout outside the group fills `namespace` on every call and is passed over;
    # named in the arguments it is passed over the same way, since the request cannot
    # tell it from the namespace the scope filled.
    for named in ({}, {"namespace": "code-docs"}):
        out, _ = _run(_over_mcp("code-docs", **named), scope="code-docs")
        assert out.nodes == 3 and not any(n.touched for n in out.node_index)
    # Any other namespace the arguments name is still checked.
    with pytest.raises(ValidationError, match="'code-other' is not an indexed member"):
        _run(_over_mcp("code-docs", namespace="code-other"), scope="code-docs")
    out, _ = _run(_over_mcp(WEB), scope=WEB)
    assert [n.label for n in out.node_index if n.touched] == [WEB]


def test_the_reply_draws_every_member_from_one_edge_read(env):
    out, degraded = _call()
    assert env["reads"] == [{"org": ORG, "members": list(MEMBERS), "limit": service.EDGE_ROWS + 1}]
    assert out.summary == (
        "Service diagram of platform: 3 repositories, 5 contract edges (a lower bound)."
    )
    assert out.as_of == f"{API}@{'a' * 12}, {BILLING}@{'c' * 12}, {WEB}@{'b' * 12}"
    assert (out.tier, out.epistemic, out.causes) == (
        "contract",
        "lower_bound",
        [CAUSE_CONTRACT_MATCH, CAUSE_DEPLOYMENT_UNKNOWN],
    )
    assert check_flowchart(out.mermaid) == []
    assert out.mermaid.splitlines()[1] == "%% code.diagram service of platform"
    assert [(n.id, n.label, n.path, n.line, n.touched) for n in out.node_index] == [
        ("n1", API, "", 0, True),
        ("n2", BILLING, "", 0, False),
        ("n3", WEB, "", 0, False),
    ]
    assert (out.nodes, out.edges, out.cached, degraded) == (3, 5, False, [])
    (trace,) = env["traces"]
    assert (trace["route"], trace["query"], trace["ns"], trace["abstain"]) == (
        "diagram_service",
        "platform",
        API,
        False,
    )
    assert trace["args"] == {
        "kind": "service",
        "max_nodes": 60,
        "max_edges": 120,
        "repo_group": "platform",
        "cached": False,
    }
    assert trace["returned_ids"] == [] and trace["returned_paths"] == []


def test_a_second_identical_call_is_served_from_the_process_cache(env):
    first, _ = _call()
    second, _ = _call()
    assert second.cached and second.mermaid == first.mermaid
    # each call is served a copy of the entry, with its own trace run
    assert not first.cached and second.trace_run_id != first.trace_run_id
    assert len(env["reads"]) == 1
    # two state reads on the miss (before and after the build), one on the hit
    assert env["repo"].calls == ["all_state_many"] * 3
    assert [t["args"]["cached"] for t in env["traces"]] == [False, True]


def test_the_group_is_authorized_on_every_call_before_the_cache(env):
    _call()
    env["gates"][WEB] = False
    with pytest.raises(AuthInsufficientError, match=f"members you cannot read: {WEB}"):
        _call()
    assert len(env["reads"]) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"namespace": WEB},  # another node is touched
        {"max_edges": 5},
        {"max_nodes": 5},
    ],
)
def test_the_requests_namespace_and_caps_key_the_entry(env, change):
    _call()
    out, _ = _call(**change)
    assert not out.cached and len(env["reads"]) == 2


@pytest.mark.parametrize("key", ["git_head", WATERMARK_KEYS[0]])
def test_a_member_whose_graph_stamp_moved_is_a_miss(env, key):
    _call()
    env["repo"].state[WEB][key] = {**env["repo"].state[WEB][key], "value": "d" * 40}
    out, _ = _call()
    assert not out.cached and len(env["reads"]) == 2


def test_a_stamp_that_moved_during_the_build_is_served_and_not_stored(env):
    def ingest() -> None:
        env["repo"].state[API]["git_head"]["value"] = "e" * 40

    env["built"]["during"] = ingest
    out, _ = _call()
    # the reply names the heads it was drawn from, read before the build
    assert out.as_of.split(", ")[0] == f"{API}@{'a' * 12}"
    env["built"]["during"] = None
    assert not _call()[0].cached
    assert _call()[0].cached


def test_a_degraded_build_is_served_with_its_notes_and_not_stored(env):
    def capped() -> None:
        degradations.partial("code_index", "contract_edges_capped")

    env["built"]["during"] = capped
    out, degraded = _call()
    assert out.nodes == 3 and degraded == ["code_index: contract_edges_capped"]
    env["built"]["during"] = None
    assert not _call()[0].cached


def test_an_edge_read_past_its_row_bound_is_noted_and_not_stored(env, monkeypatch):
    # FIVE holds one row more than the bound, the one row the read takes to know it cut some
    monkeypatch.setattr(service, "EDGE_ROWS", len(FIVE) - 1)
    out, degraded = _call()
    assert out.edges == 5 and degraded == ["code_index: contract_edges_capped"]
    assert not _call()[0].cached


def test_an_edge_read_that_fills_its_row_bound_exactly_is_stored(env, monkeypatch):
    monkeypatch.setattr(service, "EDGE_ROWS", len(FIVE))
    out, degraded = _call()
    assert out.edges == 5 and degraded == []
    assert _call()[0].cached
