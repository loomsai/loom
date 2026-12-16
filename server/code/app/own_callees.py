"""The callee rows whose target the repository defines.

The compiler tier writes a `calls` edge for every reference it resolves, so the callees
it lists for a function lead with built-ins and library methods (`builtins::getattr`,
`typing::MutableMapping::setdefault`): true edges to names the index holds no definition
of, and nowhere an agent can go. The parser tier writes an edge only when it binds the
call to a definition. The callee slice of code.search's risk block, its precomputed row
and the callees of the neighbours block all read through here.
"""

from __future__ import annotations

from typing import Any

from server.code.store.index import prefer_scip_edges


def own_callees(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """`rows` (callee edges of both tiers as `edges_for_symbols(own_first=True)` marks
    them, order kept) after the compiler preference, without the rows whose target the
    namespace does not define. The preference runs first: where the compiler bound a
    call site to a library, the parser's guess at the same site stays out."""
    return [r for r in prefer_scip_edges(rows) if r["own"]]
