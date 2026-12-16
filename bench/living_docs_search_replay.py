"""The top-3 search replay: the share of top-3 knowledge hits on sections an open mark
ranks lower, with marks ignored and with marks served, on the history replay's final state
(the target: 30 % fewer stale sections in the top 3).

Two query sets:

    corpus    generated from the replay's corpus.jsonl with --seed: for each replayed
              document that holds an anchor, each section heading and each symbol name
              its anchors name, one query each, at most QUERIES_MAX per repository.
    captured  the operator's own searches (--captured: JSONL rows with `query`, never
              committed). `loom.agent_events` keeps a digest of a query, not its text, so
              the text comes from the operator's own log.

Each query runs through knowledge.search twice, top 10 over every replayed code namespace
(repos.json): with marks ignored (the step that moves a marked hit below its fresh peers
replaced by the identity, in this process only: no setting changes) and with marks served.
A query counts only when its top 10 with marks ignored holds a hit: every document of
those namespaces is a replayed one, and a query with none measures nothing. A set's figure
is the share of its top-3 hits whose section an open mark demotes, before and after, each
with its Wilson 90 % interval, and the number of queries. The corpus set passes at a 30 %
reduction; a captured set under SMALL queries is reported as `small`.

Run after living_docs_replay.py, with its env file and output directory:

    export PYTHONPATH=$PWD
    .venv/bin/python bench/living_docs_search_replay.py --env-file $PWD/.env --replay out \\
        --seed 7 [--captured searches.jsonl]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from bench.code_dependents_replay import load_env  # noqa: E402
from bench.living_docs_label import Rate, read_jsonl, share_text  # noqa: E402

TOP = 3
PAGE = 10
QUERIES_MAX = 500  # corpus queries per repository
REDUCTION_BAR = 0.30  # the target
SMALL = 30  # captured queries under which the set is reported as small


def corpus_queries(docs: Iterable[Mapping[str, Any]], seed: int) -> list[str]:
    """Each repository's distinct headings and anchored symbol names, at most QUERIES_MAX
    of them drawn with `seed`, repositories in name order."""
    by_repo: dict[str, set[str]] = defaultdict(set)
    for d in docs:
        by_repo[d["repository"]].update(t.strip() for t in (*d["headings"], *d["names"]))
    rng = random.Random(seed)
    out: list[str] = []
    for repo in sorted(by_repo):
        queries = sorted(by_repo[repo] - {""})
        out += rng.sample(queries, QUERIES_MAX) if len(queries) > QUERIES_MAX else queries
    return out


def marked(hits: Sequence[Any]) -> Rate:
    """Of the top-3 hits, those whose section an open mark ranks lower."""
    top = hits[:TOP]
    return Rate(sum(1 for h in top if h._lowered_by is not None), len(top))


def reduction(before: Rate, after: Rate) -> float | None:
    """1 - after / before: the part of the marked top-3 share that served marks removed;
    None when no top-3 hit was marked with marks ignored."""
    if not before.k or before.point is None or after.point is None:
        return None
    return 1 - after.point / before.point


def figure(queries: int, before: Rate, after: Rate, *, small: bool) -> dict[str, Any]:
    return {
        "queries": queries,
        "before": before.as_dict(),
        "after": after.as_dict(),
        "reduction": reduction(before, after),
        "small": small,
    }


async def search(query: str, org: str, namespaces: Sequence[str], *, served: bool) -> list[Any]:
    """The hits knowledge.search serves for `query`, with or without marks moving them."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import hit_marks
    from server.knowledge.app.knowledge_search import handle_knowledge_search

    request = KnowledgeSearchInput(
        org=org, namespace=namespaces[0], namespaces=list(namespaces), query=query, top_k=PAGE
    )
    if served:
        return list((await handle_knowledge_search(request)).results)
    with mock.patch.object(hit_marks, "_demoted", lambda hits, flags: hits):
        return list((await handle_knowledge_search(request)).results)


async def measure(
    queries: Sequence[str], org: str, namespaces: Sequence[str]
) -> tuple[int, Rate, Rate]:
    """(queries kept, top-3 marked before, after): a query is kept when its top 10 with
    marks ignored holds a hit."""
    kept, before, after = 0, Rate(0, 0), Rate(0, 0)
    for query in queries:
        ignored = await search(query, org, namespaces, served=False)
        if not ignored:
            continue
        served = await search(query, org, namespaces, served=True)
        b, a = marked(ignored), marked(served)
        kept += 1
        before, after = Rate(before.k + b.k, before.n + b.n), Rate(after.k + a.k, after.n + a.n)
    return kept, before, after


async def replay(args: argparse.Namespace) -> dict[str, Any]:
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.code.app.index.repo_registry import refresh_db_repos
    from server.core.ch import get_client, set_query_tag
    from server.operations.base import Role
    from server.wiring import wire

    wire()  # the insert stampers and observers the handlers' writes need
    repos = json.loads((args.replay / "repos.json").read_text())
    namespaces = sorted({r["namespace"] for r in repos})
    set_current_auth(
        AuthInfo(
            subject="living-docs-search-replay",
            org=args.org,
            namespaces=tuple(namespaces),
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    await get_client().connect()
    await refresh_db_repos(force=True)
    report: dict[str, Any] = {}
    try:
        set_query_tag("living-docs-search-replay corpus")
        docs = read_jsonl(args.replay / "corpus.jsonl")
        n, before, after = await measure(corpus_queries(docs, args.seed), args.org, namespaces)
        report["corpus"] = figure(n, before, after, small=False)
        report["corpus"]["passes"] = (report["corpus"]["reduction"] or 0.0) >= REDUCTION_BAR
        if args.captured:
            set_query_tag("living-docs-search-replay captured")
            queries = [str(r["query"]) for r in read_jsonl(args.captured) if r.get("query")]
            n, before, after = await measure(queries, args.org, namespaces)
            report["captured"] = figure(n, before, after, small=n < SMALL)
    finally:
        await get_client().disconnect()
    return report


def render(report: Mapping[str, Any]) -> str:
    """The Markdown of a report, as docs/benchmarks/results.md takes it."""
    lines = [
        "| Query set | Queries | Top-3 marked, marks ignored | Top-3 marked, marks served |"
        " Reduction |",
        "| --- | ---: | --- | --- | ---: |",
    ]
    for name, f in report.items():
        cells = [share_text(f["before"]), share_text(f["after"])]
        reduction = "—" if f["reduction"] is None else f"{f['reduction']:.0%}"
        label = name + (" (small)" if f["small"] else "")
        lines.append(f"| {label} | {f['queries']} | {cells[0]} | {cells[1]} | {reduction} |")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    ap.add_argument("--replay", type=Path, required=True, help="the replay's output directory")
    ap.add_argument("--env-file", required=True, help="the replay's .env")
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--captured", type=Path, help="JSONL rows with `query`")
    ap.add_argument("--org", default="living-docs-replay")
    args = ap.parse_args(argv)
    load_env(str(Path(args.env_file).resolve()))
    # a mark is served to a reader of its repository: the replayed ones must be configured
    os.environ["LOOM_CODE_REPOS_JSON"] = (args.replay / "repos.json").read_text()
    report = asyncio.run(replay(args))
    (args.replay / "search.json").write_text(json.dumps(report, indent=2, sort_keys=True))
    print(render(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
