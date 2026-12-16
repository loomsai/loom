"""The calls diagram: a symbol's callers and callees, walked as code.callers and
code.callees walk them (`graph_walk`), on the call edges only."""

from __future__ import annotations

import asyncio
from typing import Any, NamedTuple

from server.code.api.models_diagram import CodeDiagramInput
from server.code.api.models_symbol import CodeCallersInput, CodeEdgeWire
from server.code.app.spans import code_span, span_attrs
from server.code.app.symbol.graph import _not_found, ambiguous_seeds, graph_seeds, graph_walk
from server.code.app.symbol.resolve import walk_ids
from server.code.domain.diagram import DiagramGraph, Site, Symbol, calls_graph
from server.code.store.index import CodeRepo
from server.core.ch_params import chunks
from server.core.errors import NotFoundError, ValidationError

WALK_EDGES_MAX = 500  # not a setting: code.callers' own edge cap, its `max_nodes` bound
SPAN_IDS = 500  # ids one `symbol_spans_by_ids` statement reads
_CANDIDATES_SHOWN = 8


async def build_calls(
    repo: CodeRepo,
    org: str,
    ns: str,
    args: dict[str, Any],
    *,
    input: CodeDiagramInput,
) -> DiagramGraph:
    """The calls diagram of `args` (`symbol_id` or `name`, `depth`, `direction`): the
    subject resolved once, then one walk per direction asked, both at once."""
    depth, direction = int(args["depth"]), str(args["direction"])
    walk_input = CodeCallersInput(
        org=org,
        namespace=ns,
        agent=input.agent,
        user_id=input.user_id,
        consumer=input.consumer,
        name=str(args.get("name", "")),
        symbol_id=str(args.get("symbol_id", "")),
        depth=depth,
        max_nodes=min(WALK_EDGES_MAX, 2 * input.max_edges),
        edge_kinds=["calls"],
        include_ambiguous=False,
        include_lessons=False,
    )
    sides = ("callers", "callees") if direction == "both" else (direction,)
    with code_span("diagram.calls.walk", depth=depth) as sp:
        seeds, overlay = await graph_seeds(repo, org, ns, walk_input, direction="callers")
        if not seeds:
            raise NotFoundError(_not_found(walk_input, overlay))
        if distinct := ambiguous_seeds(seeds):
            raise ValidationError(_ambiguous(walk_input.name, distinct, seeds))
        walks = await asyncio.gather(
            *(
                graph_walk(repo, org, ns, walk_input, direction=d, seeds=seeds, overlay=overlay)
                for d in sides
            )
        )
        span_attrs(sp, edges=sum(len(w.edges) for w in walks))
    at = await located(repo, org, ns, seeds, [e for w in walks for e in w.edges])
    return calls_graph(
        {side: [at.site(e) for e in w.edges] for side, w in zip(sides, walks, strict=True)},
        starts={side: [at.id(i) for i in w.seed_ids] for side, w in zip(sides, walks, strict=True)},
        subjects=list(dict.fromkeys(str(row["symbol_id"]) for row in seeds)),
        symbols=at.symbols,
        direction=direction,
        depth=depth,
        max_nodes=input.max_nodes,
        max_edges=input.max_edges,
        causes=[c for w in walks for c in w.env.causes],
        walk_cap=walk_input.max_nodes if any(w.truncated for w in walks) else 0,
    )


class Located(NamedTuple):
    """Where walked edges' ends are defined (`located`)."""

    canon: dict[str, str]  # a walked id -> the id of the definition it names
    symbols: dict[str, Symbol]  # a definition's id (or an external end's) -> its symbol

    def id(self, walked: str) -> str:
        return self.canon.get(walked, walked)

    def site(self, e: CodeEdgeWire) -> Site:
        """Edge `e` with each end under its definition's id."""
        return Site(
            self.id(e.from_symbol_id), self.id(e.to_symbol_id), e.path, e.line, e.confidence, e.tier
        )


async def located(
    repo: CodeRepo, org: str, ns: str, rows: list[dict[str, Any]], edges: list[CodeEdgeWire]
) -> Located:
    """Where `rows` (the definitions in hand, the first row of an id winning) and each end
    of `edges` are defined: the rows first, then one read of the other ends
    (`_spans`); an end defined nowhere the index reads is external, named alone."""
    known: dict[str, dict[str, Any]] = {}
    for row in rows:
        for sid in walk_ids(row):
            known.setdefault(sid, row)
    ends = {e.from_symbol_id: e.from_symbol for e in edges}
    ends |= {e.to_symbol_id: e.to_symbol for e in edges}
    for row in await _spans(repo, org, ns, [i for i in ends if i not in known]):
        known |= dict.fromkeys(walk_ids(row), row)
    canon = {sid: str(row["symbol_id"]) for sid, row in known.items()}
    symbols = {
        canon.get(sid, sid): _symbol(known[sid]) if sid in known else Symbol(qualified_name)
        for sid, qualified_name in ends.items()
    }
    symbols |= {str(row["symbol_id"]): _symbol(row) for row in reversed(rows)}
    return Located(canon, symbols)


async def _spans(repo: CodeRepo, org: str, ns: str, ids: list[str]) -> list[dict[str, Any]]:
    """Where each of `ids` is defined, in statements of at most SPAN_IDS ids, together."""
    parts = [p[i : i + SPAN_IDS] for p in chunks(ids) for i in range(0, len(p), SPAN_IDS)]
    found = await asyncio.gather(*(repo.symbol_spans_by_ids(org, ns, p) for p in parts))
    return [row for rows in found for row in rows]


def _symbol(row: dict[str, Any]) -> Symbol:
    return Symbol(
        str(row["qualified_name"]),
        str(row.get("path") or ""),
        int(row.get("start_line") or 0),
        str(row.get("tier") or ""),
    )


def _ambiguous(name: str, distinct: list[str], seeds: list[dict[str, Any]]) -> str:
    """The refusal of a subject that resolves to too many definitions to draw, naming the
    first of them where they are defined."""
    where: dict[str, str] = {}
    for row in seeds:
        where.setdefault(str(row["qualified_name"]), f"{row.get('path')}:{row.get('start_line')}")
    shown = ", ".join(f"{qn} {where[qn]}" for qn in distinct[:_CANDIDATES_SHOWN])
    return (
        f"{name!r} resolves to {len(distinct)} definitions: {shown}; pass symbol_id or qualify it"
    )
