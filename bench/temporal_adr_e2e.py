"""End-to-end bi-temporal correctness on a decision timeline, with no LLM.

Two architecture decision records follow each other (ADR-01, then ADR-02 at
2026-11-01T00:00:00Z) and are written in two ingestions, A then B. The harness
reads them back across the memory plane (`memory.get`, `memory.search`,
`memory.list`) and the facts plane (`facts.list`, `facts.traverse` and
`facts.path`, typed and untyped) and compares every answer with what
`bench/temporal_adr_scenario.py` derives from the half-open oracle in
`bench/temporal_assertions.py`:

  1. future_effective: before an approved decision takes effect, the previous
     one answers.
  2. delayed_ingestion: `known_as_of` between the two ingestions sees what Loom
     held then; current knowledge sees the later record. The facts plane takes
     `as_of` only and must refuse `known_as_of` (`PAST_TIME_UNSUPPORTED`).
  3. half_open_boundary: one second before the handoff only ADR-01 answers, at
     the handoff only ADR-02 does: no overlap and no gap.
  4. provenance: each answer resolves to the file and commit of its own
     decision, and before the first decision nothing answers.

Record time is the server's clock, so the ingestion dates are modelled by the
order of A and B. A `known_as_of` newer than the settle window answers
`pending`; the harness polls until it settles, which takes about the window
(`--settle-timeout-s`). It needs no LLM. Run it with the fake LLM and embedder to avoid
provider charges: each write and search calls the configured embedder, and a real LLM
turns on the conflict resolver, which judges B's revision. It writes only
to two namespaces it creates, named from one run id, and erases only those on exit: a
name that already exists, or a registration that fails, stops the run before its first
write.

The memory plane is read from the two-ingestion namespace. The facts plane is
read from a second namespace written once with the final state: re-sending ADR-01
closed leaves its open untyped edge beside the closed one (`write_facts`).

Run (needs a live control plane + CH):
    PYTHONPATH=$PWD .venv/bin/python bench/temporal_adr_e2e.py \
        --base-url http://localhost:7777 --token "$LOOM_API_KEY" \
        --out /tmp/temporal_adr_e2e.csv

Exit 0 when every check passes, 1 when one fails, 2 when the run cannot finish: the
server is down or answers 5xx or 429, a namespace cannot be claimed, the scenario is not
fully written, ingestion B's first record stamp falls within a second of ingestion A's
last, a past-time read is still `pending` at the settle timeout, any other error stops
the run before the checks are scored, or the CSV cannot be written. A checked read refused
with any other 4xx fails its check.
"""

from __future__ import annotations

import argparse
import csv
import os
import sys
import time
import traceback
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from bench import temporal_adr_scenario as sc
from bench._http import post_json
from bench.bench_namespaces import (
    erase_on_exit_sync,
    register_body,
    remember_bench_namespace,
)

Post = Callable[[str, dict[str, Any]], dict[str, Any]]

REFUSAL_CODE = "PAST_TIME_UNSUPPORTED"
PASS, FAIL, UNSUPPORTED_OK = "PASS", "FAIL", "UNSUPPORTED-OK"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
FIELDS = ["axis", "surface", "as_of", "knowledge", "expected", "got", "verdict"]


# ---------------------------------------------------------------- pure parsing


def iso(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def stamp_time(version_ns: int) -> datetime:
    """The record time of a version stamp, to the microsecond."""
    return EPOCH + timedelta(microseconds=version_ns // 1_000)


def between_instant(stamp_a_ns: int) -> datetime:
    """A `known_as_of` that holds ingestion A and not B: one second after A's stamp."""
    return stamp_time(stamp_a_ns) + timedelta(seconds=1)


def holds(known_as_of: datetime, stamp_ns: int) -> bool:
    """Whether a read with `known_as_of` counts the version stamped `stamp_ns`
    (the server counts a version stamped inside the named microsecond)."""
    return stamp_ns <= ((known_as_of - EPOCH) // timedelta(microseconds=1)) * 1_000 + 999


def memory_keys(answer: Any) -> set[str]:
    """Every `memory_key` anywhere in an answer."""
    found: set[str] = set()
    if isinstance(answer, dict):
        for k, v in answer.items():
            if k == "memory_key" and isinstance(v, str):
                found.add(v)
            found |= memory_keys(v)
    elif isinstance(answer, list):
        for v in answer:
            found |= memory_keys(v)
    return found


def adrs_of_keys(keys: set[str]) -> set[str]:
    return {sc.ADR_BY_KEY[k] for k in keys if k in sc.ADR_BY_KEY}


def serves_value(answer: Mapping[str, Any]) -> bool:
    """Whether a `memory.get` answer serves the key's value at the time asked."""
    return bool(answer.get("found")) and answer.get("verdict", "value") == "value"


def adrs_of_facts(answer: Mapping[str, Any]) -> set[str]:
    """Every object the answer returns; the subject and relation are the scenario's own,
    so an object that is no decision is named and fails the comparison."""
    objects = {r.get("object") for r in answer.get("rows") or []}
    return {sc.ADR_BY_OBJECT.get(o) or f"unknown:{o}" for o in objects}


def adrs_of_nodes(answer: Mapping[str, Any]) -> set[str]:
    names = {n.get("entity") for n in answer.get("nodes") or []}
    return {sc.ADR_BY_OBJECT[n] for n in names if n in sc.ADR_BY_OBJECT}


def is_refusal(error: httpx.HTTPStatusError) -> bool:
    return error.response.status_code == 422 and REFUSAL_CODE in str(error)


def judge(check: sc.Check, got: set[str] | None, *, refused: bool) -> str:
    """PASS when the answer is the expected set; UNSUPPORTED-OK when a check that
    must be refused was; FAIL otherwise."""
    if check.refused:
        return UNSUPPORTED_OK if refused else FAIL
    return PASS if not refused and got == set(check.expected) else FAIL


# ---------------------------------------------------------------------- readers


@dataclass(frozen=True)
class Reader:
    post: Post
    identity: dict[str, str]
    known_as_of: str  # the `between` instant, as the wire carries it

    def times(self, check: sc.Check) -> dict[str, str]:
        out = {"as_of": check.as_of}
        if check.knowledge == "between":
            out["known_as_of"] = self.known_as_of
        return out

    @property
    def scope(self) -> dict[str, str]:
        return {"org": self.identity["org"], "namespace": self.identity["namespace"]}

    def get(self, key: str, times: Mapping[str, str]) -> dict[str, Any]:
        return self.post("memory.get", {**self.identity, "memory_key": key, **times})


def read_memory_get(r: Reader, times: Mapping[str, str]) -> set[str]:
    return {a.id for a in sc.ADRS if serves_value(r.get(a.key, times))}


def read_memory_search(r: Reader, times: Mapping[str, str]) -> set[str]:
    body = {**r.identity, "query": sc.SEARCH_QUERY, "top_k": 10, **times}
    return adrs_of_keys(memory_keys(r.post("memory.search", body).get("results", [])))


def read_memory_list(r: Reader, times: Mapping[str, str]) -> set[str]:
    return adrs_of_keys(memory_keys(r.post("memory.list", {**r.identity, **times})))


def read_facts_list(r: Reader, times: Mapping[str, str]) -> set[str]:
    body = {**r.scope, "subject": sc.SUBJECT, "relation": sc.RELATION, "limit": 50, **times}
    return adrs_of_facts(r.post("facts.list", body))


def _traverse(typed: bool) -> Callable[[Reader, Mapping[str, str]], set[str]]:
    seed = sc.SUBJECT if typed else sc.UNTYPED_SEED

    def read(r: Reader, times: Mapping[str, str]) -> set[str]:
        body = {**r.scope, "seed_entity": seed, "max_hops": 2, "labeled": typed, **times}
        return adrs_of_nodes(r.post("facts.traverse", body))

    return read


def _path(typed: bool) -> Callable[[Reader, Mapping[str, str]], set[str]]:
    start = sc.SUBJECT if typed else sc.UNTYPED_SEED

    def read(r: Reader, times: Mapping[str, str]) -> set[str]:
        found: set[str] = set()
        for a in sc.ADRS:
            body = {
                **r.scope,
                "entity_a": start,
                "entity_b": a.obj,
                "max_hops": 2,
                "labeled": typed,
            }
            if r.post("facts.path", {**body, **times}).get("found"):
                found.add(a.id)
        return found

    return read


READERS: dict[str, Callable[[Reader, Mapping[str, str]], set[str]]] = {
    "memory.get": read_memory_get,
    "memory.search": read_memory_search,
    "memory.list": read_memory_list,
    "facts.list": read_facts_list,
    "facts.traverse.typed": _traverse(True),
    "facts.traverse.untyped": _traverse(False),
    "facts.path.typed": _path(True),
    "facts.path.untyped": _path(False),
}


def _trace(r: Reader, key: str, times: Mapping[str, str]) -> set[str]:
    """The `source_trace` `key` resolves to at the same time; a key that resolves to none
    is named, so a stray source never drops out of the comparison."""
    answer = r.get(key, times)
    if serves_value(answer) and answer.get("source_trace"):
        return {answer["source_trace"]}
    return {f"unresolved:{key}"}


def source_memory_get(r: Reader, times: Mapping[str, str]) -> set[str]:
    """The source of each decision `memory.get` serves at `times`; a served one with no
    `source_trace` is named, so it fails the comparison."""
    answers = {a.key: r.get(a.key, times) for a in sc.ADRS}
    return {
        ans.get("source_trace") or f"unresolved:{key}"
        for key, ans in answers.items()
        if serves_value(ans)
    }


def source_memory_search(r: Reader, times: Mapping[str, str]) -> set[str]:
    body = {**r.identity, "query": sc.SEARCH_QUERY, "top_k": 10, **times}
    keys = memory_keys(r.post("memory.search", body).get("results", []))
    return {t for k in keys for t in _trace(r, k, times)}


def source_facts_list(r: Reader, times: Mapping[str, str]) -> set[str]:
    """Each row's `source_keys` resolved to `source_trace` at the same `as_of`, row by row.

    A row with no source, or whose sources are not its own decision's, is named, so it
    fails the comparison instead of hiding behind another row's source."""
    body = {**r.scope, "subject": sc.SUBJECT, "relation": sc.RELATION, "limit": 50, **times}
    rows = r.post("facts.list", {**body, "include_sources": True}).get("rows") or []
    found: set[str] = set()
    for row in rows:
        obj = row.get("object")
        traces = {t for k in row.get("source_keys") or [] for t in _trace(r, k, times)}
        adr = sc.ADR_BY_OBJECT.get(obj)
        if not traces:
            traces = {f"unsourced:{obj}"}
        elif adr is None or traces != {sc.BY_ID[adr].source_trace}:
            traces.add(f"not-its-source:{obj}")
        found |= traces
    return found


SOURCE_READERS: dict[str, Callable[[Reader, Mapping[str, str]], set[str]]] = {
    "memory.get": source_memory_get,
    "memory.search": source_memory_search,
    "facts.list": source_facts_list,
}


# ------------------------------------------------------------------------- run


def run_check(memory: Reader, facts: Reader, check: sc.Check) -> dict[str, str]:
    r = facts if check.surface in sc.FACTS_SURFACES else memory
    reader = (SOURCE_READERS if check.by_source else READERS)[check.surface]
    got: set[str] | None = None
    refused = False
    try:
        got = reader(r, r.times(check))
    except httpx.HTTPStatusError as e:
        status = e.response.status_code
        if is_refusal(e):
            refused = True
        elif status >= 500 or status == 429:
            raise  # the server could not answer: the run does not finish
        else:
            got = {f"HTTP {status}"}  # any other refusal is a wrong answer from the read
    return {
        "axis": check.axis,
        "surface": check.surface,
        "as_of": check.as_of,
        "knowledge": check.knowledge,
        "expected": ",".join(sorted(check.expected)) or "(none)",
        "got": "REFUSED" if refused else ",".join(sorted(got or ())) or "(none)",
        "verdict": judge(check, got, refused=refused),
    }


def ingest(post: Post, identity: dict[str, str], entries: list[dict[str, object]]) -> list[int]:
    """Write one ingestion and return the record stamp (`version`) of every entry: the
    server stamps each entry on its own, so one ingestion spans several stamps."""
    out = post("memory.bulk_set", {**identity, "entries": entries})
    versions = [w.get("version") for w in out.get("written") or []]
    if len(versions) != len(entries) or not all(versions):
        raise RuntimeError(f"ingestion was not fully written: {out.get('written')}")
    return [int(v) for v in versions]


def wait_settled(r: Reader, timeout_s: float, poll_s: float = 5.0) -> bool:
    """Poll a read at `known_as_of` until it stops answering `pending`: no fixed sleep.

    It polls the decision ingestion A did not record. A key with a version recorded by
    `known_as_of` answers at once, so only this read waits out the settle window, and
    until it has, its `pending` would pass the "not yet known" check without testing it."""
    deadline = time.monotonic() + timeout_s
    times = {"as_of": sc.AFTER_HANDOFF, "known_as_of": r.known_as_of}
    later = next(a.key for a in sc.ADRS if a.ingestion == "B")
    while True:
        if r.get(later, times).get("verdict") != "pending":
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)


def write_scenario(post: Post, identity: dict[str, str]) -> Reader:
    """Ingestion A, a gap, ingestion B; the reader's `known_as_of` falls between them."""
    stamps_a = ingest(post, identity, sc.ingestion_entries("A"))
    time.sleep(sc.INGESTION_GAP_S)
    stamps_b = ingest(post, identity, sc.ingestion_entries("B"))
    between = between_instant(max(stamps_a))
    # The cutoff holds A by construction; it must hold none of B, or the read sees part of B.
    if holds(between, min(stamps_b)):
        raise RuntimeError(
            f"known_as_of {iso(between)} does not fall between A={stamps_a} and B={stamps_b}"
        )
    return Reader(post, identity, iso(between))


def write_facts(post: Post, identity: dict[str, str], known_as_of: str) -> Reader:
    """The final state in one write, in a namespace of its own.

    Re-sending an open-ended record with its `valid_to` closes its typed fact but
    leaves its open co-occurrence edge beside the closed one, so an untyped
    `facts.traverse` or `facts.path` still reaches ADR-01 after the handoff. The
    facts plane is therefore written once, already closed, and read from here."""
    ingest(post, identity, sc.final_entries())
    # The memory reader's `between` instant, so the refusal checks send a real time.
    return Reader(post, identity, known_as_of)


def report(rows: list[dict[str, str]], out: Path) -> bool:
    """Print every verdict, then write the CSV, so a path that cannot be written loses
    no verdict."""
    print(
        f"{'axis':<18} {'surface':<24} {'as_of':<22} {'knowledge':<8} "
        f"{'expected':<14} {'got':<14} verdict"
    )
    for r in rows:
        print(
            f"{r['axis']:<18} {r['surface']:<24} {r['as_of']:<22} {r['knowledge']:<8} "
            f"{r['expected'][:14]:<14} {r['got'][:14]:<14} {r['verdict']}"
        )
    failed = [r for r in rows if r["verdict"] == FAIL]
    print(f"\ntemporal_adr_e2e: {len(rows) - len(failed)}/{len(rows)} checks passed")
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(rows)
    print(f"wrote {out}")
    return not failed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--base-url", default="http://localhost:7777")
    p.add_argument("--token", default="")
    p.add_argument("--org", default="dev")
    p.add_argument("--out", default="bench/temporal_adr_e2e.csv")
    p.add_argument(
        "--settle-timeout-s",
        type=float,
        default=300.0,
        help="how long to wait for a past-time read to stop answering `pending`",
    )
    p.add_argument("--keep-namespaces", action="store_true", help="skip the erase on exit")
    return p.parse_args(argv)


def claim(post: Post, org: str, namespace: str, *, keep: bool) -> None:
    """Register a namespace this run creates, and only then record it for the erase.

    A name that already exists belongs to someone else, and `namespace.register` would
    update it, so the run stops before it writes or erases anything there."""
    if post("namespace.get", {"org": org, "namespace": namespace}).get("found") is not False:
        raise RuntimeError(f"namespace {org}/{namespace} already exists")
    # A failed registration raises here and stops the run with its own cause.
    post(
        "namespace.register",
        register_body(org, namespace, description="temporal decision timeline", keep=keep),
    )
    remember_bench_namespace(org, namespace)


def run(post: Post, args: argparse.Namespace) -> list[dict[str, str]] | None:
    """Write both namespaces, wait for the past-time read to settle, run every check."""
    namespace = f"bench-adr-{uuid.uuid4().hex[:12]}"  # both names come from one run id
    identity = {"org": args.org, "namespace": namespace, "agent": sc.AGENT}
    facts_identity = {**identity, "namespace": f"{namespace}-facts"}
    claim(post, args.org, identity["namespace"], keep=args.keep_namespaces)
    claim(post, args.org, facts_identity["namespace"], keep=args.keep_namespaces)
    memory = write_scenario(post, identity)
    facts = write_facts(post, facts_identity, memory.known_as_of)
    print("facts plane read from a single-ingestion namespace (known two-phase gap)")
    if not wait_settled(memory, args.settle_timeout_s):
        print("known_as_of read still pending at the settle timeout", file=sys.stderr)
        return None
    return [run_check(memory, facts, c) for c in sc.CHECKS]


def main() -> int:
    args = parse_args()
    token = args.token or os.environ.get("LOOM_API_KEY", "")
    with httpx.Client() as client:
        try:
            healthy = client.get(args.base_url + "/v1/health", timeout=5.0).status_code == 200
        except httpx.TransportError as e:
            print(f"server unreachable: {e}", file=sys.stderr)
            return 2
        if not healthy:
            print("server unhealthy", file=sys.stderr)
            return 2

        def post(op: str, body: dict[str, Any]) -> dict[str, Any]:
            out: dict[str, Any] = post_json(
                client,
                f"{args.base_url}/v1/{op.removeprefix('/v1/')}",
                body,
                token=token,
                timeout_s=60.0,
            )
            return out

        with erase_on_exit_sync(post, org=args.org, keep=args.keep_namespaces):
            try:
                rows = run(post, args)
            except Exception as e:  # noqa: BLE001 — an error before the checks are scored is no failed check
                traceback.print_exc()
                print(f"run did not finish: {e}", file=sys.stderr)
                return 2
    if rows is None:
        return 2
    try:
        passed = report(rows, Path(args.out))
    except OSError as e:
        print(f"could not write {args.out}: {e}", file=sys.stderr)
        return 2
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
