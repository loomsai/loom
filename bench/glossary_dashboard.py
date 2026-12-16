"""Compare glossary navigation with hybrid search on the shipped code dashboard."""

from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import random
import re
import secrets
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, TextIO
from urllib.parse import urlsplit

import httpx

from bench.bench_namespaces import erasure_bodies, register_body
from bench.glossary_retrieval import BUDGET, DEPTH, GLOSSARY, Call, Link, caller, retrieve
from bench.knowledge_retrieval import require_real_embedder
from bench.quality import run_metadata

ROOT = Path(__file__).resolve().parents[1]
DASHBOARD = ROOT / "deploy/dashboards/code_plane.json"
QUESTIONS = ROOT / "bench/fixtures/glossary_dashboard_queries.jsonl"
FOLLOWUP = ROOT / "bench/fixtures/glossary_dashboard_followup.jsonl"
URI = "reports/code-dashboard"
ORDERS = list(itertools.permutations(("hybrid", "glossary", "ablation")))


def record(stream: TextIO, **fields: Any) -> None:
    print(json.dumps(fields, ensure_ascii=False, separators=(",", ":")), file=stream, flush=True)


def observe(
    reader: Call,
    scope: dict[str, str],
    query: str,
    arm: str,
    ids: list[str],
    passages: list[str],
    links: list[Link],
    glossary_revision: int,
) -> dict[str, Any]:
    calls: list[dict[str, Any]] = []

    def traced(op: str, **body: Any) -> dict[str, Any]:
        expanded = op == "knowledge.search" and body["uri_prefix"] == [URI]
        if expanded and arm == "ablation":
            body["query"] = query
        start = time.perf_counter()
        try:
            return reader(op, **body)
        finally:
            calls.append(
                dict(
                    op=op,
                    expanded=expanded,
                    query=body.get("query"),
                    ms=round(1000 * (time.perf_counter() - start), 3),
                )
            )

    start = time.perf_counter()
    try:
        result = retrieve(traced, scope, query, arm != "hybrid")
    except httpx.HTTPError as error:
        return dict(
            error=type(error).__name__,
            detail=str(error),
            ms=round(1000 * (time.perf_counter() - start), 3),
            calls=calls,
        )
    elapsed = round(1000 * (time.perf_counter() - start), 3)
    hits = []
    for hit in result.citations:
        idx = hit["chunk"]
        if not (
            hit["namespace"] == scope["namespace"]
            and hit["uri"] == URI
            and hit["revision"] == 1
            and 0 <= idx < len(passages)
            and passages[idx] == hit["text"]
        ):
            raise ValueError(f"unexpected passage identity: {hit}")
        revision = hit["glossary_revision"]
        if revision is not None and not (
            arm != "hybrid"
            and revision == glossary_revision
            and any(
                i == idx and re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", query, re.I)
                for alias, _, _, _, i in links
            )
        ):
            raise ValueError(f"unreviewed citation: {hit}")
        hits.append(
            dict(tile=ids[idx], glossary_revision=revision, lexical_score=hit["lexical_score"])
        )
    if len(hits) > DEPTH or sum(len(h["text"]) for h in result.citations) > BUDGET:
        raise ValueError("context exceeded the budget")
    return dict(ms=elapsed, calls=calls, hits=hits, clarification=result.clarification)


def schedule(count: int, curation_check: bool) -> Iterator[tuple[int, int, str]]:
    repeats = 2 if curation_check else len(ORDERS)
    for repeat in range(repeats):
        shuffled = list(range(count))
        random.Random(1457 + repeat).shuffle(shuffled)
        if curation_check:
            order = ("literal", "qualified") if repeat == 0 else ("qualified", "literal")
            for arm in order:
                for index in shuffled:
                    yield repeat, index, arm
        else:
            for index in shuffled:
                for arm in ORDERS[(index + repeat) % len(ORDERS)]:
                    yield repeat, index, arm


def run(client: httpx.Client, stream: TextIO, curation_check: bool) -> None:
    instrument = run_metadata(client.get("/v1/health").raise_for_status().json())
    require_real_embedder(instrument)
    if (instrument["embedding_model"], instrument["embedding_dim"]) != ("local:bge-small", 384):
        raise ValueError("use local:bge-small with 384 dimensions")
    tiles = json.loads(DASHBOARD.read_text(encoding="utf-8"))["tiles"]
    questions = [json.loads(line) for line in QUESTIONS.read_text(encoding="utf-8").splitlines()]
    if curation_check:
        questions.extend(
            json.loads(line) for line in FOLLOWUP.read_text(encoding="utf-8").splitlines()
        )
    ids = [tile["id"] for tile in tiles]
    if len(set(ids)) != len(ids) or any(not set(q["gold"]) <= set(ids) for q in questions):
        raise ValueError("invalid dashboard labels")
    passages = []
    links: list[Link] = []
    for idx, tile in enumerate(tiles):
        title = tile["title"]
        alert = tile.get("alert")
        passages.append(title + ("\nAlert condition: " + alert["condition"] if alert else ""))
        for alias in [tile["id"], *([alert["name"]] if alert else [])]:
            links.append((alias, title, URI, 1, idx))
    content = "\n\n".join(f"# Panel {idx + 1}\n\n{p}" for idx, p in enumerate(passages))
    org = "glossary-dash-" + secrets.token_hex(8)
    scope = dict(org=org, namespace="reporting")
    admin = caller(client, org, "sa:" + org, "--platform-admin", "--namespaces", "*")
    reader = caller(
        client,
        org,
        org + "-viewer",
        "--user-token",
        "--roles",
        "viewer",
        "--namespaces",
        "reporting",
    )
    admin(
        "namespace.register",
        **register_body(org, scope["namespace"], description="Dashboard glossary comparison"),
    )
    try:
        admin("grants.create", **scope, subject=org + "-viewer", role="viewer")
        written = admin("knowledge.upsert", **scope, source_uri=URI, content=content)
        if (
            written["chunks_created"] != len(tiles)
            or reader("knowledge.get", **scope, source_uri=URI)["content"] != content
        ):
            raise ValueError("ingested dashboard did not match the fixture")
        admin("knowledge.upsert", **scope, source_uri=GLOSSARY, content=json.dumps(links))
        record(
            stream,
            instrument=instrument,
            scope=scope,
            uri=URI,
            source_revision=1,
            glossary_revision=1,
            context_budget=[DEPTH, BUDGET],
            questions_sha256=hashlib.sha256(
                QUESTIONS.read_text(encoding="utf-8").encode()
            ).hexdigest(),
            passages=[dict(tile=tile, chunk=i, text=passages[i]) for i, tile in enumerate(ids)],
            queries=questions,
            links=links,
            **(
                {
                    "followup_sha256": hashlib.sha256(
                        FOLLOWUP.read_text(encoding="utf-8").encode()
                    ).hexdigest()
                }
                if curation_check
                else {}
            ),
        )
        qualified: list[Link] = [
            (spelling, term, uri, rev, chunk)
            for alias, term, uri, rev, chunk in links
            for spelling in (
                [f"{alias} panel", f"`{alias}`"] if alias in {"agents", "errors"} else [alias]
            )
        ]
        active = links
        revision = 1
        for repeat, index, arm in schedule(len(questions), curation_check):
            selected = qualified if arm == "qualified" else links
            if selected != active:
                admin(
                    "knowledge.upsert", **scope, source_uri=GLOSSARY, content=json.dumps(selected)
                )
                snapshot = reader("knowledge.get", **scope, source_uri=GLOSSARY)
                if json.loads(snapshot["content"]) != [list(entry) for entry in selected]:
                    raise ValueError("glossary replacement did not take effect")
                revision = snapshot["revision"]
                active = selected
            q = questions[index]
            observation = observe(reader, scope, q["query"], arm, ids, passages, active, revision)
            if "error" not in observation:
                seen = {h["tile"] for h in observation["hits"]}
                gold = set(q["gold"])
                observation.update(
                    all_required=not observation["clarification"] and gold <= seen,
                    wrong_sources=len(seen - gold),
                )
            if curation_check:
                observation["active_glossary_revision"] = revision
            record(stream, repeat=repeat, question=index, arm=arm, **observation)
    finally:
        for body in erasure_bodies(org, [scope["namespace"]]):
            if admin("erasure.request", **body)["status"] != "completed":
                raise ValueError("dashboard fixture cleanup incomplete")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument(
        "--curation-check", action="store_true", help="compare two reviewed alias lists"
    )
    args = parser.parse_args()
    if urlsplit(args.base_url).hostname not in {"localhost", "127.0.0.1", "::1"}:
        parser.error("use a disposable loopback instance")
    with (
        httpx.Client(base_url=args.base_url, trust_env=False) as client,
        args.out.open("x", encoding="utf-8") as stream,
    ):
        run(client, stream, args.curation_check)


if __name__ == "__main__":
    main()
