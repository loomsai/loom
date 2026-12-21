"""Kind state on the reads, and the rows judged alone, end to end.

A namespace without requirement, hypothesis or experiment rows reads no `kind_state` on
any read, a captured proposed decision included. A hypothesis row reads its kind and
status on `memory.get`, `memory.get_by_id`, `memory.list`, `memory.search`,
`context.pack`, `memory.stack` and `memory.for_file`; `memory.search` filters by each of
the three types. Two such rows under two keys are never judged against each other on the
write, however close their texts: both stay active, unmerged and unflagged. Only a
`memory.link contradicts` between two hypotheses opens a conflict, and
`namespace.worklist` lists both rows with their kind.

The refuted status is written through the store in the test process, where the
hypothesis writer will write it (`kinds_ops.add_tags`). Runs against a real Control
Plane + ClickHouse (LOOM_BASE_URL); the fake embedder and LLM do.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration.kinds_ops import KindsNamespace, add_tags, kinds_namespace

pytestmark = pytest.mark.asyncio

CLAIM = "Warming the cache before a deploy halves the first-minute latency"
CLOSE = "Warming the cache before a deploy doubles the first-minute latency"
QUERY = "warming the cache before a deploy latency"
REFUTED = ["kind-status:refuted", "kind-status-by:exp:cache-run", "kind-status-on:2026-12-14"]
PATH = "src/cache/warm.py"
# Pairs a `semantic` row is judged on: a restatement under another key, two runs whose
# results differ, and two opposed claims.
RESTATED = {"hyp:warm-cache": CLAIM, "hyp:warm-cache-again": f"{CLAIM}."}
_RUN = "Tried: warm the cache before the deploy\nConditions: staging"
RUNS = {
    "exp:warm-cache-1": f"{_RUN}\nResult: p50 latency halved",
    "exp:warm-cache-2": f"{_RUN}\nResult: p50 latency unchanged",
}
OPPOSED = {"hyp:warm-cache": CLAIM, "hyp:cold-cache": CLOSE}
FACTS = {
    "deploy_day": "Deploys go out on Tuesdays after the standup",
    "http_port": "The HTTP port of the staging server is 8123",
    "cache_ttl": "The cache entries of the deploy service live ten minutes",
}


@pytest.fixture
async def ns(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[KindsNamespace]:
    async with kinds_namespace(control_plane_url, mint_test_token, "kinds") as opened:
        yield opened


async def _hits(ns: KindsNamespace, **kw: Any) -> list[dict[str, Any]]:
    return list((await ns.search(QUERY, **kw))["results"])


async def _searched(ns: KindsNamespace, keys: set[str], query: str = QUERY) -> list[dict[str, Any]]:
    return list((await ns.searched(keys, query))["results"])


async def _rows(ns: KindsNamespace) -> dict[str, dict[str, Any]]:
    """Each key's live row as `memory.get` serves it."""
    listed = await ns.call("memory.list", limit=50)
    return {
        e["memory_key"]: await ns.call("memory.get", memory_key=e["memory_key"])
        for e in listed["entries"]
    }


async def test_a_namespace_without_kinds_reads_no_kind_state(ns: KindsNamespace) -> None:
    for key, value in FACTS.items():
        await ns.set(key, value, "semantic")
    decision = await ns.set(
        "deploy_window",
        "Deploy only before noon so the cache warms before the traffic peak",
        "decision",
        tags=["decision", "decision:proposed"],
    )
    await _searched(ns, {"deploy_day", "deploy_window"}, "deploy cache")

    bodies = {
        "memory.get": await ns.call("memory.get", memory_key="deploy_window"),
        "memory.get fact": await ns.call("memory.get", memory_key="deploy_day"),
        "memory.get_by_id": await ns.call("memory.get_by_id", memory_id=decision["memory_id"]),
        "memory.list": await ns.call("memory.list", limit=50),
        "memory.search": await ns.call("memory.search", query="deploy cache", top_k=10),
        "context.pack": await ns.call("context.pack", mode="task", query="deploy cache"),
        "context.pack startup": await ns.call("context.pack", mode="startup"),
        "memory.stack": await ns.call("memory.stack"),
        "namespace.worklist": await ns.call("namespace.worklist"),
    }
    assert bodies["memory.get"]["stage"] == "undecided"
    assert len(bodies["memory.list"]["entries"]) == 4
    for op, body in bodies.items():
        assert "kind_state" not in json.dumps(body), op


async def test_a_hypothesis_row_reads_its_kind_on_every_read(ns: KindsNamespace) -> None:
    # Pinned for memory.stack's pinned section, and about a file for memory.for_file.
    written = await ns.set("hyp:warm-cache", CLAIM, "hypothesis", pinned=True, files=[PATH])
    # The stack serves the pin with its state while the hypothesis is open, and leaves it
    # out once refuted: a refuted row is no current context, though search still finds it.
    # The stack reads ClickHouse, which under Postgres holds the row once its publication
    # lands, after the write answered.
    pinned: list[dict[str, Any]] = []

    async def _pinned() -> bool:
        nonlocal pinned
        stack = await ns.call("memory.stack")
        pinned = [e for e in stack["entries"] if e["section"] == "pinned"]
        return bool(pinned)

    await eventually(_pinned, max_wait=20.0, description="the pin on the stack")
    assert [(e["memory_key"], e["kind_state"]["status"]) for e in pinned] == [
        ("hyp:warm-cache", "open")
    ]
    await add_tags(ns, written["memory_id"], REFUTED)
    want = {
        "kind": "hypothesis",
        "status": "refuted",
        "status_by": "exp:cache-run",
        "status_on": "2026-12-14",
        "set_aside": None,
    }

    got = await ns.call("memory.get", memory_key="hyp:warm-cache")
    assert got["kind_state"] == want and got["memory_type"] == "hypothesis"
    by_id = await ns.call("memory.get_by_id", memory_id=written["memory_id"])
    assert by_id["kind_state"] == want
    listed = await ns.call("memory.list", limit=10)
    assert [e["kind_state"] for e in listed["entries"]] == [want]
    projected = await ns.call("memory.list", limit=10, fields=["value"])
    assert [e["kind_state"] for e in projected["entries"]] == [want]
    hits = await _searched(ns, {"hyp:warm-cache"})
    assert hits[0]["kind_state"] == want
    pack = await ns.call("context.pack", mode="task", query=QUERY)
    assert ns.guidance(pack, "hyp:warm-cache")["kind_state"] == want
    stack = await ns.call("memory.stack")
    assert "hyp:warm-cache" not in [e["memory_key"] for e in stack["entries"]]
    for_file = await ns.call("memory.for_file", path=PATH)
    assert [(h["memory_key"], h["kind_state"]) for h in for_file["hits"]] == [
        ("hyp:warm-cache", want)
    ]


async def test_search_filters_by_each_new_type(ns: KindsNamespace) -> None:
    rows = {
        "requirement": ("req:warm-cache", f"{CLAIM} must hold for every release"),
        "hypothesis": ("hyp:warm-cache", CLAIM),
        "experiment": ("exp:warm-cache", f"Tried: {CLAIM}\nResult: p50 fell by 40%"),
        "semantic": ("warm_cache", f"The team measured that {CLAIM.lower()}"),
    }
    for memory_type, (key, value) in rows.items():
        await ns.set(key, value, memory_type)
    await _searched(ns, {key for key, _ in rows.values()})

    status = {"requirement": "", "hypothesis": "open", "experiment": "done"}
    for memory_type, want in status.items():
        hits = await _hits(ns, memory_type=memory_type)
        assert [h["memory_key"] for h in hits] == [rows[memory_type][0]], memory_type
        assert hits[0]["memory_type"] == memory_type
        assert hits[0]["kind_state"] == {
            "kind": memory_type,
            "status": want,
            "status_by": "",
            "status_on": "",
            "set_aside": None,
        }
    semantic = await _hits(ns, memory_type="semantic")
    assert [h["memory_key"] for h in semantic] == ["warm_cache"]
    assert "kind_state" not in semantic[0]


async def _written_alone(ns: KindsNamespace, memory_type: str, rows: dict[str, str]) -> None:
    """Write `rows` in order and check each stays active, unmerged and unflagged."""
    for key, value in rows.items():
        out = await ns.set(key, value, memory_type)
        assert out["memory_key"] == key and out["status"] == "active", out
        assert not out["duplicate_of"] and not out["merged_into_key"], out
        assert out["conflict_verdict"] in ("", "clear") and out["peers"] == [], out
    await _searched(ns, set(rows))
    served = await _rows(ns)
    assert set(served) == set(rows)
    for key, row in served.items():
        assert row["value"] == rows[key] and row["status"] == "active", row
        assert not row.get("conflict_with") and not row.get("superseded_by"), row
    conflicts = await ns.call("conflicts.list", limit=50)
    assert conflicts["rows"] == []


async def test_two_hypotheses_under_two_keys_are_never_judged_revisions(ns: KindsNamespace) -> None:
    await _written_alone(ns, "hypothesis", RESTATED)


async def test_two_near_identical_experiments_write_without_conflict(ns: KindsNamespace) -> None:
    await _written_alone(ns, "experiment", RUNS)


async def test_two_close_hypotheses_write_without_conflict(ns: KindsNamespace) -> None:
    await _written_alone(ns, "hypothesis", OPPOSED)


@pytest.mark.parametrize("rows", [RESTATED, RUNS, OPPOSED], ids=["restated", "runs", "opposed"])
async def test_the_same_pairs_typed_semantic_are_judged(
    ns: KindsNamespace, rows: dict[str, str]
) -> None:
    """The control for the three cases above: written as `semantic` rows, the second row of
    each pair is merged into the first or flagged against it."""
    (first, value), (second, other) = rows.items()
    await ns.set(first, value, "semantic")
    out = await ns.set(second, other, "semantic")
    assert out["duplicate_of"] or out["merged_into_key"] or out["conflict_verdict"] == "conflict"


async def test_a_contradicts_link_between_two_hypotheses_opens_a_conflict(
    ns: KindsNamespace,
) -> None:
    await ns.set("hyp:warm-cache", CLAIM, "hypothesis")
    await ns.set("hyp:cold-cache", CLOSE, "hypothesis")
    out = await ns.call(
        "memory.link",
        from_key="hyp:warm-cache",
        to_key="hyp:cold-cache",
        relation="contradicts",
        explanation="One says the warm-up halves the latency, the other that it doubles it.",
    )
    assert out["relation"] == "contradicts" and out["conflict_opened"] is True

    keys = {"hyp:warm-cache", "hyp:cold-cache"}

    async def _both_conflicted() -> bool:
        rows = (await ns.call("conflicts.list", limit=50))["rows"]
        return {r["memory_key"] for r in rows} >= keys

    await eventually(_both_conflicted, max_wait=10.0, description="both hypotheses conflicted")
    listed = await ns.call("namespace.worklist")
    items = [i for i in listed["items"] if i["memory_key"] in keys]
    assert {i["memory_key"] for i in items} == keys, listed
    for item in items:
        assert item["memory_type"] == "hypothesis"
        assert item["kind_state"] == {
            "kind": "hypothesis",
            "status": "open",
            "status_by": "",
            "status_on": "",
            "set_aside": None,
        }
