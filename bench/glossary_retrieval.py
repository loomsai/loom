"""Paired glossary retrieval on a disposable, authenticated Loom deployment.

Run python -m bench.glossary_retrieval --help from the checkout.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import secrets
import subprocess
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from bench._http import post_json
from bench.bench_namespaces import erasure_bodies, register_body
from bench.knowledge_retrieval import require_real_embedder
from bench.quality import run_metadata

type Payload = dict[str, Any]
type Scope = dict[str, str]
type Link = tuple[str, str, str, int, int]


class Call(Protocol):
    def __call__(self, op: str, **body: Any) -> Payload: ...


GLOSSARY = "review/terms"
BUDGET = 240
DEPTH = 2
USAGE, BILLING, ACCESS, CALENDAR = (
    "reports/usage",
    "reports/billing",
    "reports/access",
    "reports/calendar",
)
DOCS = {
    USAGE: "Engaged workspace: count workspaces with a completed export in seven days.",
    BILLING: "Paying customer: count customers with a settled invoice last month.",
    ACCESS: "Enabled identity: count people with login enabled at the reporting cutoff.",
    CALENDAR: "Close the monthly report on the third business day.",
}
# Alias, canonical term and the locator reviewed in this collection (URI, revision, chunk).
LINKS: list[Link] = [
    ("QZA", "Engaged workspace", USAGE, 1, 0),
    ("AA", "Enabled identity", ACCESS, 1, 0),
    ("AA", "Paying customer", BILLING, 1, 0),
]


@dataclass
class Context:
    citations: list[Payload]
    clarification: str = ""


def retrieve(call: Call, scope: Scope, question: str, enabled: bool) -> Context:
    def search(query: str, prefix: str) -> list[Payload]:
        out = call(
            "knowledge.search",
            **scope,
            query=query,
            namespace_scope="this",
            uri_prefix=[prefix],
            search_mode="hybrid",
            top_k=DEPTH,
            rerank="none",
        )
        if out.get("ignored_args") or out.get("reranked_by"):
            raise ValueError("search did not use the fixture settings")
        hits: list[Payload] = out["results"]
        return hits

    baseline = search(question, "reports/")
    reviewed = {}
    matched = set()
    glossary_revision = None
    if enabled:
        glossary = call("knowledge.get", **scope, source_uri=GLOSSARY)
        entries = json.loads(glossary["content"]) if glossary["found"] else []
        glossary_revision = glossary.get("revision")
        for alias, term, uri, revision, chunk in entries:
            if not re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", question, re.I):
                continue
            key = uri, revision, chunk
            matched.add(key)
            for hit in search(term, uri):
                if (
                    hit["namespace"] == scope["namespace"]
                    and (hit["source_uri"], hit["revision"], hit["chunk_idx"]) == key
                    and term.casefold() in hit["content"].casefold()
                ):
                    reviewed[key] = hit
                    break

    if len(matched) > 1 and (
        len(reviewed) != len(matched)
        or len(reviewed) > DEPTH
        or sum(len(h["content"]) for h in reviewed.values()) > BUDGET
    ):
        return Context([], "Which reporting definition do you mean?")

    citations = []
    remaining = BUDGET
    seen = set()
    for h in [*reviewed.values(), *baseline]:
        key = h["source_uri"], h["revision"], h["chunk_idx"]
        if key in seen or len(h["content"]) > remaining:
            continue
        seen.add(key)
        remaining -= len(h["content"])
        citations.append(
            dict(
                namespace=h["namespace"],
                uri=key[0],
                revision=key[1],
                chunk=key[2],
                text=h["content"],
                lexical_score=h["lexical_score"],
                glossary_revision=glossary_revision if key in reviewed else None,
            )
        )
        if len(citations) == DEPTH:
            break
    return Context(citations)


def caller(client: httpx.Client, org: str, subject: str, *flags: str) -> Call:
    token = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "server.cli",
            "mint-token",
            "--org",
            org,
            "--subject",
            subject,
            "--ttl-days",
            "1",
            *flags,
        ],
        text=True,
    ).strip()

    def call(op: str, **body: Any) -> Payload:
        payload: Payload = post_json(
            client, "/v1/" + op, body, token=token, attempts=1, timeout_s=240
        )
        return payload

    return call


def require_denial(operation: Callable[[], object], status: int) -> int:
    try:
        operation()
    except httpx.HTTPStatusError as error:
        if error.response.status_code == status:
            return status
        raise
    raise ValueError(f"expected HTTP {status}")


def unlink_source(curator: Call, scope: Scope, uri: str) -> None:
    """Withdraw one source's links before erasing it. This fixture has one glossary writer."""
    glossary = curator("knowledge.get", **scope, source_uri=GLOSSARY)
    if not glossary["found"]:
        return
    entries = json.loads(glossary["content"])
    remaining = [entry for entry in entries if entry[2] != uri]
    if remaining != entries:
        curator("knowledge.upsert", **scope, source_uri=GLOSSARY, content=json.dumps(remaining))


def measure(
    reader: Call,
    scope: Scope,
    rows: list[Payload],
    name: str,
    query: str,
    required: Sequence[str],
    links: Sequence[Link],
    glossary_revision: int,
    repeats: int,
) -> None:
    # Each measured fixture document has one labelled passage at revision 1, chunk 0.
    expected = {(scope["namespace"], uri, 1, 0, DOCS[uri]) for uri in required}
    valid_marks = {
        (scope["namespace"], uri, revision, chunk, glossary_revision)
        for alias, _, uri, revision, chunk in links
        if re.search(r"(?<!\w)" + re.escape(alias) + r"(?!\w)", query, re.I)
    }
    for repeat in range(repeats):
        for enabled in (False, True) if repeat % 2 == 0 else (True, False):
            start = time.perf_counter()
            result = retrieve(reader, scope, query, enabled)
            ms = (time.perf_counter() - start) * 1000
            hits = result.citations
            if any(h["namespace"] != scope["namespace"] for h in hits):
                raise ValueError(f"{name}: citation outside the requested namespace")
            observed = {
                (h["namespace"], h["uri"], h["revision"], h["chunk"], h["text"]) for h in hits
            }
            marked = {
                (h["namespace"], h["uri"], h["revision"], h["chunk"], h["glossary_revision"])
                for h in hits
                if h["glossary_revision"] is not None
            }
            if marked - (valid_marks if enabled else set()):
                raise ValueError(f"{name}: citation marked outside the reviewed glossary")
            rows.append(
                dict(
                    case=name,
                    query=query,
                    repeat=repeat,
                    enabled=enabled,
                    expected=sorted(expected),
                    ms=round(ms, 3),
                    citations=hits,
                    clarification=result.clarification,
                    all_required=not result.clarification and expected <= observed,
                    wrong_sources=len(observed - expected),
                )
            )


def run(client: httpx.Client, repeats: int) -> Payload:
    instrument = run_metadata(client.get("/v1/health").raise_for_status().json())
    require_real_embedder(instrument)
    if not str(instrument["embedding_model"]).startswith("local"):
        raise ValueError("use the local embedder")
    org = "glossary-" + secrets.token_hex(8)
    scope = {"org": org, "namespace": "reporting"}
    private = {"org": org, "namespace": "finance"}
    admin = caller(client, org, "sa:" + org + "-admin", "--platform-admin", "--namespaces", "*")
    subject = org + "-reader"
    reader = caller(
        client,
        org,
        subject,
        "--user-token",
        "--roles",
        "viewer",
        "--namespaces",
        "reporting",
        "finance",
    )
    auditor = caller(
        client, org, org + "-auditor", "--roles", "viewer", "--namespaces", "reporting"
    )

    def writer(owner: str) -> Call:
        return caller(
            client,
            org,
            "sa:" + owner,
            "--namespaces",
            "reporting",
            "--roles",
            "writer",
            "--read-user-id",
            owner,
        )

    source_owner = org + "-usage"
    access_owner = org + "-access"
    glossary_owner = org + "-terms"
    source_writer, curator = writer(source_owner), writer(glossary_owner)
    authors = {USAGE: source_writer, ACCESS: writer(access_owner)}

    def publish(entries: list[Link]) -> None:
        curator("knowledge.upsert", **scope, source_uri=GLOSSARY, content=json.dumps(entries))

    def context(query: str) -> Context:
        return retrieve(reader, scope, query, True)

    def erase(owner: str) -> Payload:
        receipt = admin(
            "erasure.request",
            org=org,
            scope_type="user_id",
            scope_value=owner,
            requester="sa:" + org + "-admin",
        )
        if receipt["status"] != "completed":
            raise ValueError(receipt["failure_reason"])
        return {key: receipt[key] for key in ("status", "verified_at", "residue_count")}

    rows: list[Payload] = []
    checks: Payload = {}
    try:
        for collection in (scope, private):
            admin(
                "namespace.register",
                **register_body(
                    org, collection["namespace"], description="Glossary retrieval comparison"
                ),
            )
            admin("grants.create", **collection, subject=subject, role="viewer")
        for uri, text in DOCS.items():
            write = authors.get(uri, admin)
            write("knowledge.upsert", **scope, source_uri=uri, content=text)
        admin(
            "knowledge.upsert",
            **private,
            source_uri="reports/private",
            content="Finance-only QZA rule.",
        )
        admin(
            "knowledge.upsert",
            **private,
            source_uri=GLOSSARY,
            content=json.dumps([("QZA", "Finance-only", "reports/private", 1, 0)]),
        )
        publish(LINKS)
        checks["other_reader"] = require_denial(
            lambda: retrieve(auditor, private, "QZA", True), 403
        )

        def private_control() -> bool:
            return any(
                h["uri"] == "reports/private" and h["glossary_revision"] == 1
                for h in retrieve(reader, private, "QZA", True).citations
            )

        if not private_control():
            raise ValueError("missing finance control")
        cases = (
            ("absent alias", "What qualifies for QZA?", [USAGE]),
            ("ambiguous", "What qualifies for AA?", [ACCESS, BILLING]),
            ("no alias", "When does the monthly report close?", [CALENDAR]),
        )
        for name, query, required in cases:
            measure(reader, scope, rows, name, query, required, LINKS, 1, repeats)
        replacement = [("QZA", "Paying customer", BILLING, 1, 0)]
        publish(replacement)
        measure(
            reader,
            scope,
            rows,
            "replaced glossary",
            "What qualifies for QZA?",
            [BILLING],
            replacement,
            2,
            repeats,
        )
        checks["baseline_lexical_hit"] = any(
            h["lexical_score"] > 0 for r in rows if not r["enabled"] for h in r["citations"]
        )
        # Check the replacement independently of the measurements.
        if not any(
            h["uri"] == BILLING and h["glossary_revision"] == 2 for h in context("QZA").citations
        ):
            raise ValueError("replacement failed to ground the new definition")

        # Extra checks run after the paired measurements and do not enter the summary.
        admin(
            "knowledge.upsert",
            **scope,
            source_uri=BILLING,
            content="Use the quarterly invoice count.",
        )
        stale = context("QZA").citations
        if any(h["glossary_revision"] or h["text"] == DOCS[BILLING] for h in stale):
            raise ValueError("superseded definition returned")
        checks["replaced_source"] = stale

        mention = "The dashboard links to the Engaged workspace definition."
        source_writer(
            "knowledge.upsert",
            **scope,
            source_uri=USAGE,
            content=f"# Dashboard\n\n{mention}\n\n# Definition\n\n{DOCS[USAGE]}",
        )
        target = ("QZA", "Engaged workspace", USAGE, 2, 1)
        keep = ("CAL", "Close the monthly report", CALENDAR, 1, 0)
        publish([target, keep, ("AA", *target[1:]), LINKS[1], ("AA", *keep[1:])])
        checked = context("QZA").citations
        if [(h["chunk"], h["text"]) for h in checked if h["glossary_revision"]] != [
            (1, DOCS[USAGE])
        ]:
            raise ValueError("citation did not identify the reviewed definition")
        checks["reviewed_locator"] = checked
        overflow = context("AA")
        if overflow.citations or not overflow.clarification:
            raise ValueError("three definitions require clarification")
        checks["overflow"] = overflow.clarification

        if not admin("grants.revoke", **scope, subject=subject)["revoked"]:
            raise ValueError("grant was not revoked")
        checks["revoked"] = {
            "search": require_denial(lambda: context("QZA"), 403),
            "term": require_denial(
                lambda: reader("knowledge.get", **scope, source_uri=GLOSSARY), 403
            ),
            "source": require_denial(
                lambda: reader("knowledge.get", **scope, source_uri=USAGE), 403
            ),
        }
        if not private_control():
            raise ValueError("revocation affected unrelated grant")
        admin("grants.create", **scope, subject=subject, role="viewer")
        if not any(h["glossary_revision"] for h in context("QZA").citations):
            raise ValueError("grant restoration did not restore the control")

        unlink_source(curator, scope, USAGE)
        unlink_source(curator, scope, USAGE)  # retry after the curation step
        snapshot = reader("knowledge.get", **scope, source_uri=GLOSSARY)
        if snapshot["revision"] != 4 or any(e[2] == USAGE for e in json.loads(snapshot["content"])):
            raise ValueError("retirement retained a link or rewrote the glossary on retry")
        if any(h["glossary_revision"] for h in context("QZA").citations):
            raise ValueError("withdrawn alias still grounded a citation")
        checks["source_erasure"] = erase(source_owner)
        if reader("knowledge.get", **scope, source_uri=USAGE)["found"] or any(
            h["uri"] == USAGE for h in context("QZA").citations
        ):
            raise ValueError("erased source still visible")
        if not any(
            h["uri"] == CALENDAR and h["glossary_revision"] == 4 for h in context("CAL").citations
        ):
            raise ValueError("unrelated term lost after source erasure")
        checks["surviving_links"] = json.loads(
            reader("knowledge.get", **scope, source_uri=GLOSSARY)["content"]
        )
        # A source can also disappear before its curator receives the retirement request.
        checks["independent_erasure"] = erase(access_owner)
        incomplete = context("AA")
        if incomplete.citations or not incomplete.clarification:
            raise ValueError("partially supported ambiguity returned a definition")
        unlink_source(curator, scope, ACCESS)
        restored = context("AA").citations
        cleaned = json.loads(reader("knowledge.get", **scope, source_uri=GLOSSARY)["content"])
        if any(e[2] == ACCESS for e in cleaned) or not any(
            h["uri"] == CALENDAR and h["glossary_revision"] for h in restored
        ):
            raise ValueError(
                "curator failed to retire the missing source and retain its alternative"
            )
        checks["independent_erasure"].update(
            clarification=incomplete.clarification, remaining=cleaned
        )
        checks["glossary_erasure"] = erase(glossary_owner)
        after = context("CAL").citations
        control = context("When does the monthly report close?").citations
        if (
            reader("knowledge.get", **scope, source_uri=GLOSSARY)["found"]
            or any(h["glossary_revision"] for h in after)
            or not any(h["uri"] == CALENDAR and h["text"] == DOCS[CALENDAR] for h in control)
        ):
            raise ValueError("glossary erasure failed the surviving-source control")
        checks["after_glossary_erasure"] = after
        checks["calendar_control"] = control
    finally:
        for body in erasure_bodies(org, ["reporting", "finance"]):
            cleanup = admin("erasure.request", **body)
            if cleanup["status"] != "completed":
                raise ValueError(cleanup["failure_reason"])
    summary = {}
    for enabled in (False, True):
        arm = [r for r in rows if r["enabled"] == enabled]
        summary["on" if enabled else "off"] = dict(
            calls=len(arm),
            all_required=sum(r["all_required"] for r in arm) / len(arm),
            wrong_sources=sum(r["wrong_sources"] for r in arm),
            p95_ms=sorted(r["ms"] for r in arm)[math.ceil(0.95 * len(arm)) - 1],
        )
    return dict(
        instrument=instrument,
        scope=scope,
        repeats=repeats,
        passage_budget=DEPTH,
        character_budget=BUDGET,
        summary=summary,
        checks=checks,
        rows=rows,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", required=True)
    parser.add_argument(
        "--out", type=Path, required=True, help="JSONL run header and per-query rows"
    )
    parser.add_argument("--repeats", type=int, default=6)
    args = parser.parse_args()
    if (
        urlsplit(args.base_url).hostname not in {"localhost", "127.0.0.1", "::1"}
        or args.repeats < 1
    ):
        parser.error("use a disposable loopback instance and a positive repeat count")
    with httpx.Client(base_url=args.base_url, trust_env=False) as client:
        report = run(client, args.repeats)
    rows = report.pop("rows")
    with args.out.open("w", encoding="utf-8") as stream:
        print(json.dumps(report), file=stream)
        for row in rows:
            print(json.dumps(row), file=stream)
    print(json.dumps(report["summary"], indent=2))


if __name__ == "__main__":
    main()
