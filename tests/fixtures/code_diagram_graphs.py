"""The graphs the Mermaid goldens are rendered from.

`tests/unit/test_code_mermaid.py` renders each entry of `GRAPHS` and compares it with
`tests/fixtures/code_diagram/<name>.mmd` byte for byte; the dashboard's vitest parses every
golden with Mermaid itself. The graphs have the shapes the diagram kinds draw: directories
for `module`, symbols with `path:line` for `calls` and `change`, repositories for
`service`, plus adversarial text as every node label, subgraph title and edge label, and
the largest graph the caps allow. The `*_drawn` and `service_*` graphs are what
code.diagram's builders (`server/code/domain/diagram.py`) draw from rows.
"""

from __future__ import annotations

from dataclasses import dataclass

from server.code.domain.contracts import ContractEdge
from server.code.domain.diagram import (
    DiagramGraph,
    ModuleDir,
    ModuleEdge,
    Site,
    Symbol,
    calls_graph,
    change_graph,
    module_graph,
    service_graph,
)
from server.code.domain.mermaid import (
    Direction,
    EdgeStyle,
    MEdge,
    MNode,
    MSubgraph,
    NodeClass,
    render_flowchart,
)

# Text a label must survive: Mermaid keywords, edge and class syntax, quotes, entities, markup,
# directives, the characters the builder escapes, control characters, CJK and emoji.
ADVERSARIAL_LABELS = (
    "end",
    "o--x",
    '"quoted"',
    "#35;",
    "<script>",
    "`md`",
    "%%{init}",
    "a|b",
    "a;b",
    "A&lt;B",
    "line\nbreak",
    "tab\there",
    "nul\x00byte",
    "调用者 函数",
    "emoji 😀 🚀 label",
    "click n1 call x()",
    "style n1 fill:#f00",
    "style::Builder<T>",
    "x --> y",
    "a:::b",
    "[brackets] (parens) {braces}",
    "50% off",
)


@dataclass(frozen=True)
class FixtureGraph:
    nodes: tuple[MNode, ...]
    edges: tuple[MEdge, ...]
    subgraphs: tuple[MSubgraph, ...] = ()
    direction: Direction = "LR"
    comment: str = ""

    def render(self) -> str:
        return render_flowchart(
            self.nodes,
            self.edges,
            direction=self.direction,
            subgraphs=self.subgraphs,
            comment=self.comment,
        )


def _dir(path: str, label: str, group: str = "", cls: NodeClass = "") -> MNode:
    return MNode(key=path, label=label, path=path, group=group, cls=cls)


def _symbol(
    key: str, name: str, path: str, line: int, group: str = "", cls: NodeClass = ""
) -> MNode:
    label = f"{name} ({path}:{line})" if path else name
    return MNode(key=key, label=label, path=path, line=line, group=group, cls=cls)


_MODULE_DIRS = (
    _dir("server/code/app", "app/", group="server/code"),
    _dir("server/code/domain", "domain/", group="server/code"),
    _dir("server/code/store", "store/", group="server/code"),
    _dir("server/core", "core/"),
    _dir("server/memory", "memory/"),
)
_MODULE_EDGES = (
    MEdge("server/code/app", "server/code/domain", "41 calls"),
    MEdge("server/code/app", "server/code/store", "27 calls"),
    MEdge("server/code/store", "server/core", "9 calls"),
    MEdge("server/memory", "server/core", "3 calls", style="dotted"),
)
_CODE = MSubgraph("server/code", "server/code/")


def _max_size() -> FixtureGraph:
    """200 nodes in 40 subgraphs nested two deep, 400 labelled edges, every node classed, and
    every label at its escaped cap of 100 units: a number, 15 quotes (6 units each), an emoji
    (2) and an ASCII tail cut to fit with its "…"."""
    worst = '"' * 15 + "😀" + "x" * 70
    subgraphs = []
    for top in range(20):
        subgraphs.append(MSubgraph(f"t{top:02d}", f"{top:02d}{worst}"))
        subgraphs.append(MSubgraph(f"c{top:02d}", f"{top:02d}{worst}", parent=f"t{top:02d}"))
    nodes = [
        MNode(
            key=f"s{i:03d}",
            label=f"{i:03d}{worst}",
            path=f"src/pkg{i // 10:02d}/mod{i:03d}.py",
            line=i + 1,
            cls="touched" if i % 2 else "external",
            group=f"c{i // 10:02d}",
        )
        for i in range(200)
    ]
    nodes.append(MNode(key="more", label="1,234 more not shown", cls="more"))
    styles: tuple[EdgeStyle, ...] = ("solid", "thick", "dotted")
    edges = [
        MEdge(
            f"s{i:03d}",
            f"s{(i + step) % 200:03d}",
            f"{k:05d} call sites at {k:04d}",
            style=styles[k % 3],
        )
        for k, (i, step) in enumerate((i, step) for step in (1, 7) for i in range(200))
    ]
    return FixtureGraph(
        tuple(nodes), tuple(edges), tuple(subgraphs), comment="code.diagram calls at 0123abc"
    )


GRAPHS: dict[str, FixtureGraph] = {
    "module_basic": FixtureGraph(
        _MODULE_DIRS,
        _MODULE_EDGES,
        (_CODE,),
        direction="TB",
        comment="code.diagram module at 1a2b3c4",
    ),
    "module_external": FixtureGraph(
        (
            *_MODULE_DIRS,
            _dir("ext:pydantic", "pydantic", cls="external"),
            _dir("ext:clickhouse_connect", "clickhouse_connect", cls="external"),
        ),
        (
            *_MODULE_EDGES,
            MEdge("server/code/app", "ext:pydantic", "6 calls", style="dotted"),
            MEdge("server/code/store", "ext:clickhouse_connect", "14 calls", style="dotted"),
        ),
        (_CODE,),
        direction="TB",
        comment="code.diagram module at 1a2b3c4",
    ),
    "module_folded": FixtureGraph(
        (
            _dir("server/code", "code/"),
            _dir("server/core", "core/"),
            _dir("server/memory", "memory/"),
            MNode(key="more", label="7 more not shown", cls="more"),
        ),
        (
            MEdge("server/code", "server/core", "52 calls"),
            MEdge("server/memory", "server/core", "18 calls"),
            MEdge("server/memory", "server/code", "2 calls", style="dotted"),
        ),
        direction="TB",
        comment="code.diagram module at 1a2b3c4",
    ),
    "calls_both": FixtureGraph(
        (
            _symbol(
                "sym:read", "handle_code_read", "server/code/app/read.py", 204, "f1", "touched"
            ),
            _symbol("sym:fill", "fill_verified_ranges", "server/code/app/read.py", 147, "f1"),
            _symbol("sym:blob", "_verified_blob", "server/code/app/read.py", 84, "f1"),
            _symbol("sym:ops", "code_read_op", "server/code/api/ops.py", 382),
            _symbol("sym:show", "show_file", "server/code/app/index/gitrepo.py", 1310),
        ),
        (
            MEdge("sym:ops", "sym:read"),
            MEdge("sym:read", "sym:fill", style="thick"),
            MEdge("sym:fill", "sym:blob", "2 sites"),
            MEdge("sym:blob", "sym:show"),
        ),
        (MSubgraph("f1", "server/code/app/read.py"),),
        comment="code.diagram calls at 1a2b3c4",
    ),
    "calls_truncated": FixtureGraph(
        (
            _symbol(
                "sym:seed", "caller_counts", "server/code/store/index/edges.py", 635, cls="touched"
            ),
            _symbol("sym:a", "brief_callers", "server/code/app/review_brief.py", 512),
            _symbol("sym:b", "annotate_units", "server/code/app/fan_in.py", 88),
            _symbol("sym:c", "risk_amp", "server/code/app/risk.py", 140),
            MNode(key="more", label="12 more not shown", cls="more"),
        ),
        (
            MEdge("sym:a", "sym:seed", "3 sites"),
            MEdge("sym:b", "sym:seed"),
            MEdge("sym:c", "sym:seed"),
        ),
        direction="TB",
        comment="code.diagram calls at 1a2b3c4",
    ),
    "calls_external": FixtureGraph(
        (
            _symbol("sym:seed", "render_map", "server/code/app/context.py", 264, cls="touched"),
            _symbol("sym:put", "put", "server/core/ttl_cache.py", 120),
            _symbol("ext:dumps", "json.dumps", "", 0, cls="external"),
            _symbol("ext:sha", "hashlib.sha256", "", 0, cls="external"),
        ),
        (
            MEdge("sym:seed", "sym:put"),
            MEdge("sym:seed", "ext:dumps", style="dotted"),
            MEdge("sym:seed", "ext:sha", "2 sites", style="dotted"),
        ),
        comment="code.diagram calls at 1a2b3c4",
    ),
    # Each label names a node, the subgraph that holds it and the edge leaving it; the
    # `%%{init}` subgraph nests in the `"quoted"` one.
    "labels_adversarial": FixtureGraph(
        tuple(
            MNode(
                key=f"k{i:02d}",
                label=label,
                path=f"adversarial/{i:02d}.py",
                line=i + 1,
                group=f"sg{i:02d}",
                cls="touched" if i == 0 else "",
            )
            for i, label in enumerate(ADVERSARIAL_LABELS)
        ),
        tuple(
            MEdge(f"k{i:02d}", f"k{i + 1:02d}", label)
            for i, label in enumerate(ADVERSARIAL_LABELS[:-1])
        ),
        tuple(
            MSubgraph(f"sg{i:02d}", label, parent="sg02" if i == 6 else "")
            for i, label in enumerate(ADVERSARIAL_LABELS)
        ),
        comment="code.diagram calls at 1a2b3c4",
    ),
    "max_size": _max_size(),
}


def _drawn(graph: DiagramGraph, comment: str) -> FixtureGraph:
    """A graph as code.diagram's own builders draw it, `more` node included."""
    return FixtureGraph(
        tuple(graph.mermaid_nodes()),
        tuple(graph.edges),
        tuple(graph.subgraphs),
        graph.direction,
        comment,
    )


def _module_drawn() -> DiagramGraph:
    """`server/` lowered to one level and folded to fit 6 nodes: an outside directory and
    a `more` node."""
    dirs = [ModuleDir(f"code/{d}", n) for d, n in (("app", 40), ("store", 25), ("api", 12))]
    dirs += [ModuleDir(d, n) for d, n in (("memory", 30), ("core", 9), ("cli", 4), ("", 2))]
    dirs += [ModuleDir(f"tasks/{i}", 1) for i in range(4)]
    edges = [
        ModuleEdge("code/app", "code/store", True, 31, 0.95, True),
        ModuleEdge("code/api", "code/app", True, 12, 0.9, True),
        ModuleEdge("memory", "core", True, 7, 0.6, False),
        ModuleEdge("code/app", "lib/clickhouse", False, 5, 0.9, False),
        ModuleEdge("cli", "tools/dev", False, 2, 0.5, False),
        ModuleEdge("tasks/0", "core", True, 1, 0.9, True),
    ]
    return module_graph(
        dirs,
        edges,
        base="server/",
        depth=2,
        requested_depth=2,
        max_nodes=6,
        max_edges=20,
        scope_files=127,
        keys_total=len(dirs),
    )


def _calls_drawn() -> DiagramGraph:
    """Both directions at depth 2: a file subgraph, an external callee, merged sites."""
    symbols = {
        "s": Symbol("server.code.app.read::handle_code_read", "server/code/app/read.py", 204),
        "f": Symbol("server.code.app.read::fill_verified_ranges", "server/code/app/read.py", 147),
        "w": Symbol(
            "server.code.app.result_lessons::WithLessons::__call__",
            "server/code/app/result_lessons.py",
            195,
        ),
        "r": Symbol("server.transport.http::run_op", "server/transport/http.py", 88, "treesitter"),
        "x": Symbol("asyncio::gather"),
    }
    walks = {
        "callers": [
            Site("w", "s", "server/code/app/result_lessons.py", 201, 1.0, "scip"),
            Site("r", "w", "server/transport/http.py", 90, 0.7, "treesitter"),
        ],
        "callees": [
            Site("s", "f", "server/code/app/read.py", 230, 1.0, "scip"),
            Site("s", "f", "server/code/app/read.py", 260, 1.0, "scip"),
            Site("s", "x", "server/code/app/read.py", 240, 0.6, "treesitter"),
        ],
    }
    return calls_graph(
        walks,
        starts={"callers": ["s"], "callees": ["s"]},
        subjects=["s"],
        symbols=symbols,
        direction="both",
        depth=2,
        max_nodes=60,
        max_edges=120,
        causes=["treesitter_only_files"],
    )


GRAPHS["module_drawn"] = _drawn(_module_drawn(), "code.diagram module at 1a2b3c4")
GRAPHS["calls_drawn"] = _drawn(_calls_drawn(), "code.diagram calls at 1a2b3c4")


def _service_drawn() -> DiagramGraph:
    """A four-member group seen from its API: HTTP, IDL and package edges, the web
    client's calls of two API routes summed on one edge, and its IDL use of the API on a
    second edge between the same two nodes."""
    api, web, billing, fulfil = "code-orders-api", "code-web", "code-billing", "code-fulfil"
    order = "proto:acme.orders.v1.OrderRequest"
    edges = [
        ContractEdge(web, api, "http_route", "GET /v1/orders/{}", 7),
        ContractEdge(web, api, "http_route", "POST /v1/orders", 2),
        ContractEdge(billing, api, "idl", order, 3),
        ContractEdge(fulfil, api, "idl", order, 1),
        ContractEdge(web, api, "idl", order, 1),
        ContractEdge(web, billing, "package_export", "npm:@acme/billing-sdk", 4),
    ]
    return service_graph(
        edges,
        [api, web, billing, fulfil],
        group="checkout",
        lead=api,
        max_nodes=60,
        max_edges=120,
    )


def _service_folded() -> DiagramGraph:
    """Sixteen members in a ring of HTTP calls, drawn in five nodes and three edges."""
    members = [f"code-svc-{i:02d}" for i in range(16)]
    edges = [
        ContractEdge(members[i], members[(i + 1) % 16], "http_route", f"GET /v1/r{i}", 16 - i)
        for i in range(16)
    ]
    return service_graph(
        edges, members, group="platform", lead=members[0], max_nodes=5, max_edges=3
    )


GRAPHS["service_drawn"] = _drawn(_service_drawn(), "code.diagram service of checkout")
GRAPHS["service_folded"] = _drawn(_service_folded(), "code.diagram service of platform")


def _change_drawn() -> DiagramGraph:
    """A merged PR's three touched functions in two files with a caller and an external
    callee; the call on a line the change rewrote is drawn thick."""
    read, blob = "server/code/app/read.py", "server/code/app/blob.py"
    symbols = {
        "t1": Symbol("server.code.app.read::handle_code_read", read, 204),
        "t2": Symbol("server.code.app.read::fill_verified_ranges", read, 147),
        "t3": Symbol("server.code.app.blob::verified_blob", blob, 84),
        "c": Symbol("server.transport.http::run_op", "server/transport/http.py", 88, "treesitter"),
        "x": Symbol("asyncio::gather"),
    }
    sites = [
        Site("c", "t1", "server/transport/http.py", 90, 0.7, "treesitter"),
        Site("t1", "t2", read, 230, 1.0, "scip"),
        Site("t2", "t3", read, 160, 1.0, "scip"),
        Site("t1", "x", read, 240, 0.6, "treesitter"),
    ]
    return change_graph(
        ["t1", "t2", "t3"],
        sites,
        symbols=symbols,
        old_lines={read: [(228, 232)]},
        new_lines={},
        title="Change diagram of PR #7 (merged as 1a2b3c4)",
        pr_number=7,
        merged=True,
        max_nodes=60,
        max_edges=120,
        causes=["treesitter_only_files"],
        unplaced=[f"{read}:12"],
    )


GRAPHS["change_drawn"] = _drawn(_change_drawn(), "code.diagram change at 1a2b3c4")
