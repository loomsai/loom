"""The module diagram: a scope's directories and the call sites between them, read from
`code_files` and `code_edges` alone, so it needs no summary, rank or stats worker."""

from __future__ import annotations

import asyncio
from typing import Any

from server.code.app.spans import code_span, span_attrs
from server.code.domain.diagram import (
    MODULE_EDGE_FILES_MAX,
    MODULE_PAIR_ROWS,
    MODULE_TREE_ROWS,
    DiagramGraph,
    ModuleDir,
    ModuleEdge,
    fold_module_edges,
    module_graph,
)
from server.code.domain.dir_scope import base_dir
from server.code.store.index import CodeRepo
from server.core.errors import NotFoundError


async def build_module(
    repo: CodeRepo,
    org: str,
    ns: str,
    args: dict[str, Any],
    *,
    max_nodes: int,
    max_edges: int,
) -> DiagramGraph:
    """The module diagram of `args` (`prefix`, `depth`, `indexed`). A tree wider than one
    read carries is read a level shallower, and at depth 1 keeps the directories with the
    most files; a scope over MODULE_EDGE_FILES_MAX files is drawn without edges."""
    prefix, depth = str(args["prefix"]), int(args["depth"])
    base = base_dir(prefix)
    read_depth = depth
    with code_span("diagram.module.tree", depth=depth) as sp:
        while True:
            tree = await repo.module_tree(
                org,
                ns,
                prefix=prefix,
                base=base,
                depth=read_depth,
                indexed=tuple(args["indexed"]),
                limit=MODULE_TREE_ROWS,
            )
            if read_depth == 1 or not tree or int(tree[0]["keys_total"]) <= len(tree):
                break
            read_depth -= 1
        span_attrs(sp, results=len(tree), depth=read_depth)
    if not tree:
        raise NotFoundError(
            f"no indexed file under prefix {prefix!r}; code.files path_prefix={prefix} "
            "lists what is indexed"
        )
    scope_files = int(tree[0]["scope_files"])
    skipped = scope_files > MODULE_EDGE_FILES_MAX
    edges: list[ModuleEdge] = []
    capped = False
    if not skipped:
        with code_span("diagram.module.edges", depth=read_depth) as sp:
            pairs, paths = await asyncio.gather(
                repo.module_call_edges(
                    org, ns, prefix=prefix, base=base, depth=read_depth, limit=MODULE_PAIR_ROWS
                ),
                repo.callee_paths(org, ns, prefix=prefix, limit=MODULE_PAIR_ROWS),
            )
            edges, folded_capped = fold_module_edges(pairs, paths, prefix=prefix, base=base)
            # either read cut drops edges: a pair whose callee path is not read goes too
            capped = folded_capped or max(len(pairs), len(paths)) >= MODULE_PAIR_ROWS
            span_attrs(sp, edges=len(edges), truncated=capped)
    return module_graph(
        [ModuleDir(str(r["key"]), int(r["files"])) for r in tree],
        edges,
        base=base,
        depth=read_depth,
        requested_depth=depth,
        max_nodes=max_nodes,
        max_edges=max_edges,
        scope_files=scope_files,
        keys_total=int(tree[0]["keys_total"]),
        edges_skipped=skipped,
        edges_capped=capped,
    )
