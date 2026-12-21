"""Read receipts: a read's answer leaves a row naming the revision of each item it carried.

A run that read one revision of a memory still names that revision after the next is
written, and a replaced document's earlier read names the revision it served. The hash
is the stored one from every op and from either table a row is read through, a governed
definition names the shared copy it served, two writers' rows under one key each keep
their own revision, a revision the read could not name safely reads as not recorded, no
row holds content or query text, an unmapped person only a trusted caller may name is
ignored from another token, namespace and user erasure remove the rows, and with
receipts off a read still answers.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import pytest_asyncio

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually, overrides_adopted  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("read-receipts")
FIRST = "the nightly backup of the orders cluster runs at 02:00 UTC"
SECOND = "the nightly backup of the orders cluster runs at 04:30 UTC"
QUERY = "when does the nightly backup of the orders cluster run"
# A write that copies the row and writes no search document. A change of expiry and a
# verification write the search document again at the row's version.
LOCK = {"mode": "no_delete", "reason": "kept for the audit"}

_COLUMNS = (
    "kind, namespace, item_key, version, content_sha256, doc_version, chunk_idx, operation,"
    " request_id, run_id, actor, token_id, agent, user_id, session_id, consumer"
)


def _ns(label: str) -> str:
    return f"rr-{label}-{uuid.uuid4().hex[:6]}"


def _run_id(label: str) -> str:
    return f"rr-{label}-{uuid.uuid4().hex[:8]}"


def _receipts(ch: Any, namespace: str, org: str = ORG, **equals: Any) -> list[dict[str, Any]]:
    """The namespace's receipts, oldest first, narrowed by column equality."""
    where = "".join(f" AND {column} = {{{column}:String}}" for column in equals)
    return list(
        ch.query(
            f"SELECT {_COLUMNS} FROM loom.read_receipts"
            f" WHERE org = {{org:String}} AND namespace = {{ns:String}}{where}"
            " ORDER BY ts, item_key, chunk_idx",
            parameters={"org": org, "ns": namespace, **equals},
        ).named_results()
    )


async def _landed(ch: Any, namespace: str, org: str = ORG, **equals: Any) -> list[dict[str, Any]]:
    """The receipts once at least one matches: a receipt is written after the answer."""

    async def rows() -> list[dict[str, Any]]:
        return _receipts(ch, namespace, org, **equals)

    return await eventually(rows, description=f"a receipt of {equals or namespace} lands")


async def _read(
    caller: Any, op: str, run: str = "", *, request_id: str = "", **body: Any
) -> dict[str, Any]:
    """One op as `caller` (the body may name another namespace or agent), in `run` when
    it names one, under `request_id` when given."""
    payload = {"org": caller.org, "namespace": caller.namespace, "agent": caller.agent, **body}
    headers = {"X-Loom-Run-Id": run} if run else None
    result = await caller.transport.post_with_meta(
        f"/v1/{op}", payload, extra_headers=headers, request_id=request_id or None
    )
    return result.data


def _request_id(label: str) -> str:
    return f"rr-{label}-{uuid.uuid4().hex[:12]}"


async def _stored(
    ch: Any, namespace: str, key: str, agent: str = "w", table: str = "loom.memory"
) -> tuple[int, str]:
    """The version and content hash of the live row under `key`, once ClickHouse holds
    it. A shared copy stores no hash."""
    sha = "''" if table == "loom.shared" else "toString(content_sha256)"
    whose = "" if table == "loom.shared" else " AND agent = {agent:String}"

    async def row() -> list[tuple[int, str]]:
        return list(
            ch.query(
                f"SELECT version, {sha} FROM {table} FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                f" AND memory_key = {{key:String}}{whose} AND tombstoned_at IS NULL",
                parameters={"org": ORG, "ns": namespace, "key": key, "agent": agent},
            ).result_rows
        )

    [(version, sha256)] = await eventually(row, description=f"{table} holds {key}")
    return int(version), str(sha256)


async def _stored_hash(ch: Any, namespace: str, key: str) -> str:
    return (await _stored(ch, namespace, key))[1]


async def test_a_run_that_read_one_revision_still_names_it_after_the_next(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, before, after = _ns("rev"), _run_id("before"), _run_id("after")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("backup_window", FIRST, memory_type="semantic")
        first = await _read(a, "memory.get", before, memory_key="backup_window")
        await a.memory.set("backup_window", SECOND, memory_type="semantic")
        second = await _read(a, "memory.get", after, memory_key="backup_window")
    assert second["version"] > first["version"]
    assert second["content_sha256"] != first["content_sha256"]

    [later] = await _landed(ch_client, ns, run_id=after)
    assert (later["version"], later["content_sha256"]) == (
        second["version"],
        second["content_sha256"],
    )
    # the earlier run's receipt is the revision it read, not the key's latest
    [earlier] = await _landed(ch_client, ns, run_id=before)
    assert (earlier["version"], earlier["content_sha256"]) == (
        first["version"],
        first["content_sha256"],
    )
    assert (earlier["kind"], earlier["item_key"], earlier["chunk_idx"]) == (
        "memory",
        "backup_window",
        -1,
    )
    assert (earlier["operation"], earlier["agent"]) == ("memory.get", "w")
    assert earlier["request_id"]


async def test_every_op_records_the_stored_hash_of_a_row(
    control_plane_url: str, ch_client: Any
) -> None:
    """A search hit and a key lookup of one revision carry one hash, the stored one. The
    hash memory.get serves is of the decoded value, and differs for an object with a null
    field: a receipt still records the stored hash."""
    from loom import Agent

    ns, run = _ns("hash"), _run_id("one")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("backup_window", FIRST, memory_type="semantic")
        await a.memory.set("retention", {"days": 30, "legal_hold": None}, memory_type="semantic")

        async def found() -> bool:
            hits = await _read(a, "memory.search", run, query=QUERY, top_k=5)
            return any(h["memory_key"] == "backup_window" for h in hits["results"])

        await eventually(found, description="the search returns the fact")
        await _read(a, "memory.get", run, memory_key="backup_window")
        await _read(a, "memory.get", run, memory_key="retention")
        await _read(a, "memory.bulk_get", run, memory_keys=["retention"])

    stored = await _stored_hash(ch_client, ns, "backup_window")

    async def both_ops() -> list[dict[str, Any]]:
        rows = _receipts(ch_client, ns, item_key="backup_window", run_id=run)
        return rows if {"memory.search", "memory.get"} <= {r["operation"] for r in rows} else []

    rows = await eventually(both_ops, description="the search's and the lookup's receipts land")
    hashes = {r["operation"]: r["content_sha256"] for r in rows}
    assert hashes["memory.search"] == hashes["memory.get"] == stored

    async def both_lookups() -> list[dict[str, Any]]:
        rows = _receipts(ch_client, ns, item_key="retention", run_id=run)
        return rows if {"memory.get", "memory.bulk_get"} <= {r["operation"] for r in rows} else []

    lookups = await eventually(both_lookups, description="both lookups' receipts land")
    assert {r["content_sha256"] for r in lookups} == {
        await _stored_hash(ch_client, ns, "retention")
    }
    assert len({r["version"] for r in lookups}) == 1


async def test_a_row_read_by_id_for_a_file_or_in_the_stack_is_recorded(
    control_plane_url: str, ch_client: Any
) -> None:
    """The reads that reach a row without a search (by its id, by a file it is about, as a
    pinned row of the stack) name it in their answer without a revision: the receipt
    holds the stored revision the read selected."""
    from loom import Agent

    ns, run = _ns("ops"), _run_id("ops")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        fact = await _read(
            a, "memory.set", memory_key="backup_window", value=FIRST, files=["ops/backup.py"]
        )
        await a.memory.pin("pager", "the on-call pager follows rotation 7", "semantic")

        by_id = await _read(a, "memory.get_by_id", run, memory_id=fact["memory_id"])
        assert by_id["found"] is True

        async def served(op: str, names: str, key: str, **body: Any) -> bool:
            out = await _read(a, op, run, **body)
            return any(row["memory_key"] == key for row in out[names])

        async def pinned() -> bool:
            return await served("memory.stack", "entries", "pager")

        async def about_the_file() -> bool:
            return await served("memory.for_file", "printed", "backup_window", path="ops/backup.py")

        await eventually(pinned, description="the stack carries the pinned row")
        await eventually(about_the_file, description="the file's block prints the row")

    read = {
        "memory.get_by_id": "backup_window",
        "memory.for_file": "backup_window",
        "memory.stack": "pager",
    }

    async def every_op() -> dict[str, dict[str, Any]]:
        rows = _receipts(ch_client, ns, run_id=run)
        newest = {r["operation"]: r for r in rows if r["item_key"] == read.get(r["operation"])}
        return newest if set(newest) == set(read) else {}

    receipts = await eventually(every_op, description="each read's receipt lands")
    for op, key in read.items():
        recorded = (receipts[op]["version"], receipts[op]["content_sha256"])
        assert recorded == await _stored(ch_client, ns, key), op


async def test_a_file_lookup_records_the_callers_row_of_another_namespace(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """Where the deployment's default scope is `all_mine`, a file's block also prints the
    rows the caller wrote in their other namespaces: such a row's receipt is filed under
    the namespace that holds it, with the revision stored there."""
    from loom import Agent

    home, records, run = _ns("home"), _ns("records"), _run_id("own")
    repo, path = f"repo:{uuid.uuid4().hex[:10]}", f"ops/{uuid.uuid4().hex[:6]}/backup.py"
    owner = mint_test_token(org=ORG, namespaces=[home, records], roles=["writer"], subject="w")
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="rr-operator")

    async def default_scope(**body: Any) -> httpx.Response:
        """Set or clear the scope a read with no named scope takes (deployment-wide)."""
        async with httpx.AsyncClient(timeout=30.0) as http:
            return await http.post(
                f"{control_plane_url}/v1/admin/settings.set",
                json={"name": "memory_search_default_namespace_scope", **body},
                headers={"Authorization": f"Bearer {operator}"},
            )

    async def printed(a: Any) -> bool:
        out = await _read(a, "memory.for_file", run, path=path, tags=[repo])
        return [hit["namespace"] for hit in out["hits"]] == [records]

    async with Agent(
        org=ORG, namespace=home, agent="w", base_url=control_plane_url, api_key=owner
    ) as a:
        await _read(
            a,
            "memory.set",
            namespace=records,
            memory_key="backup_window",
            value=FIRST,
            files=[path],
            tags=[repo],
        )
        assert (await default_scope(value="all_mine")).status_code == 200
        try:
            await eventually(
                lambda: printed(a),
                max_wait=30.0,
                description="the file's block prints the caller's row of another namespace",
            )
        finally:
            cleared = await default_scope(clear=True)
            assert cleared.status_code == 200, cleared.text
            await overrides_adopted()  # every process serves the shipped scope again

    stored = await _stored(ch_client, records, "backup_window")
    rows = await _landed(ch_client, records, run_id=run)
    assert {(r["operation"], r["item_key"], r["version"], r["content_sha256"]) for r in rows} == {
        ("memory.for_file", "backup_window", *stored)
    }
    assert _receipts(ch_client, home, run_id=run) == []  # filed where the row is, only there


async def test_a_row_read_through_both_tables_records_its_stored_hash(
    control_plane_url: str, ch_client: Any
) -> None:
    """A lock writes the row again and leaves its search document, so the two hold
    different versions of one content. A context pack names its rows without a version
    and reads them through either table, so the version its receipt holds is either
    table's or none: the hash is the content's all the same."""
    from loom import Agent

    ns = _ns("lock")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("backup_window", FIRST, memory_type="semantic")
        await _read(a, "memory.lock", memory_key="backup_window", **LOCK)

        async def packed() -> str:
            rid = _request_id("pack")
            out = await _read(a, "context.pack", request_id=rid, query=QUERY)
            return rid if "02:00 UTC" in str(out) else ""

        rid = await eventually(packed, description="the pack prints the fact")

    stored = await _stored_hash(ch_client, ns, "backup_window")
    [row] = await _landed(ch_client, ns, request_id=rid, item_key="backup_window")
    assert row["content_sha256"] == stored


async def test_two_writers_rows_under_one_key_each_keep_their_own_revision(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns = _ns("two")
    async with (
        Agent(org=ORG, namespace=ns, agent="planner", base_url=control_plane_url) as planner,
        Agent(org=ORG, namespace=ns, agent="builder", base_url=control_plane_url) as builder,
    ):
        await planner.memory.set("backup_window", FIRST, memory_type="semantic")
        await builder.memory.set("backup_window", SECOND, memory_type="semantic")

        async def both() -> str:
            rid = _request_id("two")
            out = await _read(planner, "memory.search", request_id=rid, agent="*", query=QUERY)
            hits = [h for h in out["results"] if h["memory_key"] == "backup_window"]
            return rid if len(hits) == 2 else ""

        rid = await eventually(both, description="the search returns both writers' rows")

    rows = await _landed(ch_client, ns, request_id=rid, item_key="backup_window")
    assert {(r["version"], r["content_sha256"]) for r in rows} == {
        await _stored(ch_client, ns, "backup_window", "planner"),
        await _stored(ch_client, ns, "backup_window", "builder"),
    }
    assert len(rows) == 2


ARR = {
    "term": "ARR",
    "aliases": ["annual recurring revenue"],
    "body": "Yearly subscription revenue.",
}
ARR_CORRECTED = {**ARR, "body": "Yearly subscription revenue, net of churn and discounts."}
ARR_KEY, ARR_QUERY = "definition/arr", "what is our ARR this year"


async def _promote(admin: Any, namespace: str, value: dict[str, Any]) -> None:
    """Write `namespace`'s definition and promote the revision just written."""
    row = {"namespace": namespace, "agent": "-", "memory_key": ARR_KEY}
    await _read(admin, "memory.set", **row, value=value, memory_type="definition")
    got = await _read(admin, "memory.get", **row)
    await _read(admin, "memory.promote", **row, approved_sha256=got["content_sha256"])


async def test_a_governed_definition_names_the_shared_copy_it_served(
    control_plane_url: str, ch_client: Any, admin: Any
) -> None:
    """A query that names a governed term is served the namespace's shared copy. Its
    receipt names that copy before and after a correction, and never the reader's own
    row under the same key, which the answer does not carry."""
    from loom import Agent

    ns = _ns("term")

    async def governed_read(bot: Any, body: str) -> str:
        """A search by `bot` that was served the definition with `body`: its request id."""

        async def served() -> str:
            rid = _request_id("term")
            out = await _read(bot, "memory.search", request_id=rid, query=ARR_QUERY, top_k=5)
            texts = [str(h["content_excerpt"]) for h in out["results"] if h.get("governed")]
            return rid if any(body in text for text in texts) else ""

        return await eventually(served, description=f"the search serves {body!r}")

    async with Agent(org=ORG, namespace=ns, agent="bot", base_url=control_plane_url) as bot:
        await bot.memory.set(ARR_KEY, "my own note: ARR is what a pirate says")
        await _promote(admin, ns, ARR)
        before = await governed_read(bot, ARR["body"])
        first = await _stored(ch_client, ns, ARR_KEY, table="loom.shared")
        first_hash = (await _stored(ch_client, ns, ARR_KEY, "-"))[1]

        await _promote(admin, ns, ARR_CORRECTED)
        after = await governed_read(bot, "net of churn")
        second = await _stored(ch_client, ns, ARR_KEY, table="loom.shared")
        second_hash = (await _stored(ch_client, ns, ARR_KEY, "-"))[1]

    own = await _stored(ch_client, ns, ARR_KEY, "bot")
    assert second[0] > first[0] and len({first_hash, second_hash, own[1]}) == 3
    [earlier] = await _landed(ch_client, ns, request_id=before, item_key=ARR_KEY)
    [later] = await _landed(ch_client, ns, request_id=after, item_key=ARR_KEY)
    assert (earlier["version"], earlier["content_sha256"]) == (first[0], first_hash)
    assert (later["version"], later["content_sha256"]) == (second[0], second_hash)


async def _served_whole(reader: Any, key: str, **body: Any) -> tuple[str, dict[str, Any]]:
    """A search by `reader` that served `key` its whole body: its request id and the hit."""

    async def served() -> tuple[str, dict[str, Any]] | None:
        rid = _request_id("body")
        out = await _read(reader, "memory.search", request_id=rid, bodies="unit", **body)
        hits = [h for h in out["results"] if h["memory_key"] == key]
        return (rid, hits[0]) if hits and not hits[0].get("body_truncated") else None

    return await eventually(served, description=f"a search serves {key} whole")


async def test_a_whole_body_names_the_row_it_was_read_from(
    control_plane_url: str, ch_client: Any
) -> None:
    """`bodies="unit"` reads a hit's row after the legs, and the answer carries that
    read's text: the receipt names the row as that read held it. A row locked since it
    was indexed is past the version its search document holds."""
    from loom import Agent

    ns = _ns("body")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("backup_window", FIRST, memory_type="semantic")
        written = await _stored(ch_client, ns, "backup_window")
        await _read(a, "memory.lock", memory_key="backup_window", **LOCK)

        async def locked() -> tuple[int, str] | None:
            now = await _stored(ch_client, ns, "backup_window")
            return now if now[0] > written[0] else None

        stored = await eventually(locked, description="the lock writes a newer row")
        rid, hit = await _served_whole(a, "backup_window", query=QUERY)

    assert FIRST in hit["content_excerpt"]
    assert hit["version"] < stored[0]  # the search document is the row as it was indexed
    [receipt] = await _landed(ch_client, ns, request_id=rid, item_key="backup_window")
    assert (receipt["version"], receipt["content_sha256"]) == stored


REVENUE_NOTE = "The yearly subscription revenue target is ten million."


async def test_a_promoted_rows_whole_body_names_its_shared_copy(
    control_plane_url: str, ch_client: Any, admin: Any
) -> None:
    """Under shared scope a promoted row is served from its copy in `loom.shared`, which
    stores no hash: the receipt names the copy's version and holds the hash of the value
    the copy carries, which the row it was promoted from stores."""
    from loom import Agent

    ns = _ns("copy")
    row = {"namespace": ns, "agent": "-", "memory_key": "revenue-note"}
    async with Agent(org=ORG, namespace=ns, agent="bot", base_url=control_plane_url) as bot:
        await _read(admin, "memory.set", **row, value=REVENUE_NOTE, memory_type="semantic")
        await _read(admin, "memory.promote", **row)
        rid, hit = await _served_whole(
            bot, "revenue-note", query="yearly subscription revenue", scope="shared", top_k=5
        )

    assert hit["content_excerpt"] == REVENUE_NOTE
    copy = await _stored(ch_client, ns, "revenue-note", table="loom.shared")
    source = await _stored(ch_client, ns, "revenue-note", "-")
    assert copy[0] != source[0]
    [receipt] = await _landed(ch_client, ns, request_id=rid, item_key="revenue-note")
    assert (receipt["version"], receipt["content_sha256"]) == (copy[0], source[1])


async def test_a_receipt_names_the_run_its_requests_exposure_row_names(
    control_plane_url: str, ch_client: Any
) -> None:
    """A read that names a run in its body is filed under that run, and one that names
    none under the run bound to the request: the exposure ledger's rule, so a receipt
    and the exposure row of one request join on the run."""
    from loom import Agent

    ns, bound, named = _ns("run"), _run_id("bound"), _run_id("named")
    by_body, by_header = _request_id("body"), _request_id("header")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _read(
            a,
            "memory.set",
            memory_key="backup_window",
            value=FIRST,
            memory_type="semantic",
            run_id=named,
        )

        async def found() -> bool:
            hits = await _read(a, "memory.search", query=QUERY, top_k=5)
            return bool(hits["results"])

        await eventually(found, description="the search returns the fact")
        await _read(a, "memory.search", bound, request_id=by_body, query=QUERY, run_id=named)
        await _read(a, "memory.search", bound, request_id=by_header, query=QUERY)

    def exposure_run(request_id: str) -> Any:
        async def run() -> list[str]:
            return [
                str(r[0])
                for r in ch_client.query(
                    "SELECT run_id FROM loom.memory_exposures WHERE org = {org:String}"
                    " AND namespace = {ns:String} AND request_id = {rid:String}",
                    parameters={"org": ORG, "ns": ns, "rid": request_id},
                ).result_rows
            ]

        return run

    for request_id, run in ((by_body, named), (by_header, bound)):
        [row] = await _landed(ch_client, ns, request_id=request_id)
        assert row["run_id"] == run
        exposed = await eventually(exposure_run(request_id), description="the exposure row lands")
        assert exposed == [run]


async def test_a_document_read_names_the_agent_user_and_session_that_read(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns = _ns("who")
    uri = f"doc://runbooks/backup-{uuid.uuid4().hex[:6]}"
    user, session = f"carol-{uuid.uuid4().hex[:6]}", f"sess-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="planner", base_url=control_plane_url) as a:
        await a.knowledge.add(FIRST, source_uri=uri, tags=["runbook"])
        got = await _read(a, "knowledge.get", source_uri=uri, user_id=user, session_id=session)
    [row] = await _landed(ch_client, ns, item_key=uri)
    assert (row["kind"], row["version"]) == ("document", got["revision"])
    assert (row["agent"], row["user_id"], row["session_id"]) == ("planner", user, session)


async def test_a_document_read_over_mcp_names_the_agent_user_and_session_that_read(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A `knowledge.get` through `loom_op`: its receipt and its op ledger row name the
    agent, user and session the op's arguments name."""
    from loom import Agent

    ns = _ns("who-mcp")
    uri = f"doc://runbooks/backup-{uuid.uuid4().hex[:6]}"
    user, session = f"carol-{uuid.uuid4().hex[:6]}", f"sess-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="planner", base_url=control_plane_url) as a:
        await a.knowledge.add(FIRST, source_uri=uri, tags=["runbook"])
    reader = {"agent": "planner", "user_id": user, "session_id": session}
    arguments = {"org": ORG, "namespace": ns, "source_uri": uri, **reader}
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "loom_op", "arguments": {"op": "knowledge.get", "arguments": arguments}},
    }
    token = mint_test_token(org=ORG, namespaces=[ns])
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30.0) as http:
        answered = await http.post("/mcp", json=call, headers=headers)
    assert answered.status_code == 200, answered.text[:400]
    result = answered.json()["result"]
    assert not result.get("isError"), result
    [row] = await _landed(ch_client, ns, item_key=uri)
    assert (row["kind"], row["version"]) == ("document", result["structuredContent"]["revision"])
    assert (row["agent"], row["user_id"], row["session_id"]) == ("planner", user, session)

    async def ledger_rows() -> list[tuple[Any, ...]]:
        return list(
            ch_client.query(
                "SELECT transport, agent, user_id, session_id FROM loom.agent_events"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                " AND request_id = {rid:String}",
                parameters={"org": ORG, "ns": ns, "rid": row["request_id"]},
            ).result_rows
        )

    rows = await eventually(ledger_rows, description="the op ledger row of the read lands")
    assert set(rows) == {("mcp", "planner", user, session)}


async def test_an_unmapped_person_from_a_caller_that_may_not_name_one_is_ignored(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """Only a trusted caller acting as itself may name an upstream user with no Loom
    account. From any other token the read is served as without the header, which the
    answer names in `ignored_args` and `X-Loom-Ignored-Args`, and its receipt names no
    person."""
    ns, rid = _ns("unmapped"), _request_id("unmapped")
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject="reader-svc")
    scope = {"org": ORG, "namespace": ns, "agent": "w"}
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=30.0
    ) as c:
        body = {**scope, "memory_key": "backup_window", "value": FIRST}
        assert (await c.post("/v1/memory.set", json=body)).status_code == 200
        r = await c.post(
            "/v1/memory.get",
            json={**scope, "memory_key": "backup_window"},
            headers={"X-Loom-Unmapped-Person": "U0UPSTREAM1", "X-Request-Id": rid},
        )
    assert r.status_code == 200, r.text
    assert r.json()["found"] is True
    assert r.json()["ignored_args"][0] == "X-Loom-Unmapped-Person"
    assert r.headers["X-Loom-Ignored-Args"].split(",")[0] == "X-Loom-Unmapped-Person"
    [receipt] = await _landed(ch_client, ns, request_id=rid)
    assert receipt["actor"] == "reader-svc"
    [(person,)] = ch_client.query(
        "SELECT person FROM loom.read_receipts WHERE org = {org:String}"
        " AND namespace = {ns:String} AND request_id = {rid:String}",
        parameters={"org": ORG, "ns": ns, "rid": rid},
    ).result_rows
    assert person == ""


async def test_a_hash_that_would_name_a_secret_reads_as_not_recorded(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns = _ns("high")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _read(
            a,
            "memory.set",
            memory_key="door_code",
            value="4417",
            memory_type="semantic",
            sensitivity="high",
        )
        got = await _read(a, "memory.get", memory_key="door_code")
    assert got["found"] is True
    [row] = await _landed(ch_client, ns, item_key="door_code")
    # the version is recorded; the hash of a short secret would name it
    assert (row["version"], row["content_sha256"]) == (got["version"], "")


async def test_a_replaced_documents_earlier_read_names_the_revision_it_served(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns, before, after = _ns("doc"), _run_id("before"), _run_id("after")
    uri = f"doc://runbooks/backup-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(FIRST, source_uri=uri, tags=["runbook"])

        async def searched() -> dict[str, Any]:
            out = await _read(a, "knowledge.search", before, query=QUERY, namespace_scope="this")
            return out if any(h["source_uri"] == uri for h in out["results"]) else {}

        hits = await eventually(searched, description="the search returns the document")
        [hit] = [h for h in hits["results"] if h["source_uri"] == uri]
        first = await _read(a, "knowledge.get", before, source_uri=uri)

        await a.knowledge.add(SECOND, source_uri=uri, tags=["runbook"])

        async def replaced() -> dict[str, Any]:
            got = await _read(a, "knowledge.get", after, source_uri=uri)
            return got if got["revision"] != first["revision"] else {}

        second = await eventually(replaced, description="the replacement is served")
    assert second["revision"] > first["revision"] == hit["revision"]

    async def served_before() -> list[dict[str, Any]]:
        rows = _receipts(ch_client, ns, run_id=before)
        ops = {r["operation"] for r in rows}
        return rows if {"knowledge.search", "knowledge.get"} <= ops else []

    earlier = await eventually(served_before, description="the first run's receipts land")
    assert {(r["kind"], r["item_key"], r["version"]) for r in earlier} == {
        ("document", uri, first["revision"])
    }
    # a document receipt has no hash; its chunk is the one the hit named, -1 for the whole
    assert {r["content_sha256"] for r in earlier} == {""}
    by_op = {r["operation"]: r for r in earlier}
    assert by_op["knowledge.search"]["chunk_idx"] == hit["chunk_idx"]
    assert by_op["knowledge.get"]["chunk_idx"] == -1
    assert all(r["doc_version"] > 0 for r in earlier)

    later = await _landed(ch_client, ns, run_id=after)
    assert {r["version"] for r in later} >= {second["revision"]}
    # the stored versions tell the two revisions apart too
    assert {r["doc_version"] for r in later}.isdisjoint({r["doc_version"] for r in earlier})


async def test_no_receipt_holds_content_or_query_text(
    control_plane_url: str, ch_client: Any
) -> None:
    from loom import Agent

    ns = _ns("text")
    uri = f"doc://runbooks/backup-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("backup_window", FIRST, memory_type="semantic")
        await a.knowledge.add(SECOND, source_uri=uri, tags=["runbook"])

        async def read_all() -> bool:
            hits = await _read(a, "memory.search", query=QUERY, top_k=5)
            docs = await _read(a, "knowledge.search", query=QUERY, namespace_scope="this")
            return bool(hits["results"]) and bool(docs["results"])

        await eventually(read_all, description="both searches return something")
        await _read(a, "memory.get", memory_key="backup_window")
        await _read(a, "context.pack", query=QUERY)

    async def both_kinds() -> list[dict[str, Any]]:
        rows = _receipts(ch_client, ns)
        return rows if {"memory", "document"} <= {r["kind"] for r in rows} else []

    rows = await eventually(both_kinds, description="memory and document receipts land")
    text = " ".join(str(value) for row in rows for value in row.values())
    for private in ("02:00", "04:30", "nightly backup", "orders cluster", "when does"):
        assert private not in text, private


async def test_a_list_read_leaves_one_receipt_for_each_entry_it_lists(
    control_plane_url: str, ch_client: Any
) -> None:
    """A `memory.list` page and a `knowledge.list` page each leave a `list_entry` receipt
    for every entry they return, at the version or revision it carries, under the run. A
    count lists no entry and leaves none."""
    from loom import Agent

    ns, run, counted = _ns("list"), _run_id("list"), _request_id("count")
    uri = f"doc://runbooks/backup-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("backup_window", FIRST, memory_type="semantic")
        await a.memory.set("retention", SECOND, memory_type="semantic")
        await a.knowledge.add(FIRST, source_uri=uri, tags=["runbook"])

        async def all_listed() -> bool:
            keys = await _read(a, "memory.list")
            docs = await _read(a, "knowledge.list")
            return len(keys["entries"]) == 2 and len(docs["rows"]) == 1

        await eventually(all_listed, description="both lists return every item")
        revision = (await _read(a, "knowledge.get", source_uri=uri))["revision"]
        await _read(a, "memory.list", request_id=counted, count_only=True)
        keys = await _read(a, "memory.list", run)
        docs = await _read(a, "knowledge.list", run)

    async def both_lists() -> list[dict[str, Any]]:
        rows = _receipts(ch_client, ns, run_id=run)
        return rows if len(rows) == 3 else []

    rows = await eventually(both_lists, description="both lists' receipts land")
    assert sorted((r["operation"], r["kind"], r["item_key"], r["version"]) for r in rows) == sorted(
        [
            *(
                ("memory.list", "list_entry", e["memory_key"], e["version"])
                for e in keys["entries"]
            ),
            ("knowledge.list", "list_entry", docs["rows"][0]["source_uri"], revision),
        ]
    )
    assert {r["chunk_idx"] for r in rows} == {-1}
    # The count was answered before the lists, whose rows have landed.
    assert _receipts(ch_client, ns, request_id=counted) == []


async def test_a_sources_copy_fetched_or_listed_is_receipted_in_the_private_store(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A namespace with an active mirrored source: a `knowledge.get` of the copy and a
    `knowledge.list` that lists it each leave one receipt of the copy, at the address and
    under the mirror that store it, with the source's id, in `loom.read_receipts_private`,
    and none in `loom.read_receipts`. The handlers run here as the transport runs them for
    a person's session, on a server that requires auth, which is where a copy is served."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core import instances, pg, request_work
    from server.core.ch import get_client
    from server.core.logging_config import request_id_var
    from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeListInput
    from server.knowledge.domain.access_list import AccessList
    from server.memory.store import read_receipts as store
    from server.operations.base import Role
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import settings
    from tests.integration import _mirrored_copy

    ns = _ns("copy")
    secret = f"the vault code {uuid.uuid4().hex} opens the east archive"
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    # This process sends no heartbeat: the replica check reads the table's migration.
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)

    async def served(op: str, input: Any, request_id: str) -> Any:
        """One request in a task of its own, as the transport runs it."""

        async def call() -> Any:
            set_current_auth(
                AuthInfo(
                    subject="source-owner",
                    org=ORG,
                    namespaces=(ns,),
                    roles=(Role.VIEWER,),
                    is_service_account=False,
                    session_id=str(uuid.uuid4()),
                )
            )
            request_id_var.set(request_id)
            with request_work.bind(request_work.RequestWork()):
                return await OPERATIONS_BY_NAME[op].handler(input)

        return await asyncio.create_task(call())

    ids = {"get": _request_id("get"), "list": _request_id("list")}
    marked = {"org": ORG, "ids": list(ids.values())}

    def stored(table: str) -> list[tuple[Any, ...]]:
        return sorted(
            ch_client.query(
                f"SELECT request_id, kind, namespace, item_key, source_id, content_sha256"
                f" FROM {table} WHERE org = {{org:String}} AND request_id IN {{ids:Array(String)}}",
                parameters=marked,
            ).result_rows
        )

    async def both_private() -> list[tuple[Any, ...]]:
        rows = stored("loom.read_receipts_private")
        return rows if len(rows) == 2 else []

    client = get_client()
    await client.connect()
    try:
        copy = await _mirrored_copy.install(ORG, ns, secret, AccessList(owner="source-owner"))
        got = await served(
            "knowledge.get",
            KnowledgeGetInput(org=ORG, namespace=ns, source_uri=copy.public_uri),
            ids["get"],
        )
        listed = await served(
            "knowledge.list", KnowledgeListInput(org=ORG, namespace=ns), ids["list"]
        )
        private = await eventually(both_private, description="both private receipts land")
    finally:
        try:
            await client.disconnect()
        finally:
            await pg.close_pool()

    # the copy was served, by the fetch and in the listing
    assert got.found is True and secret in got.content
    assert [r.source_uri for r in listed.rows] == [copy.public_uri]
    assert private == sorted(
        [
            (ids["get"], "source_copy", copy.mirror, copy.uri, copy.source, ""),
            (ids["list"], "list_entry", copy.mirror, copy.uri, copy.source, ""),
        ]
    )
    assert stored("loom.read_receipts") == []


def _consumers(ch: Any, namespace: str, org: str = ORG) -> dict[str, list[str]]:
    """The consumer of each of the namespace's receipts, by the item it names."""
    rows = ch.query(
        "SELECT item_key, consumer FROM loom.read_receipts"
        " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY ts, consumer",
        parameters={"org": org, "ns": namespace},
    ).result_rows
    by_item: dict[str, list[str]] = {}
    for item_key, consumer in rows:
        by_item.setdefault(str(item_key), []).append(str(consumer))
    return by_item


async def test_a_dashboard_read_keeps_its_receipt_and_names_its_consumer(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    from loom import Agent

    ns, looked, served = _ns("look"), _request_id("look"), _request_id("served")
    subject = f"frank-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject=subject)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=token
    ) as a:
        await a.memory.set("backup_window", FIRST, memory_type="semantic")
        # the dashboard names itself on every op it sends
        await _read(
            a, "memory.get", request_id=looked, memory_key="backup_window", consumer="loom-ui"
        )
        got = await _read(a, "memory.get", request_id=served, memory_key="backup_window")
    assert got["version"] > 0

    async def both() -> list[dict[str, Any]]:
        rows = _receipts(ch_client, ns)
        return rows if {looked, served} <= {r["request_id"] for r in rows} else []

    rows = await eventually(both, description="the look and the served read are receipted")
    by_request = {r["request_id"]: r for r in rows}
    assert set(by_request) == {looked, served}
    assert by_request[served] == {
        "kind": "memory",
        "namespace": ns,
        "item_key": "backup_window",
        "version": got["version"],
        "content_sha256": got["content_sha256"],
        "doc_version": 0,
        "chunk_idx": -1,
        "operation": "memory.get",
        "request_id": served,
        "run_id": "-",
        "actor": subject,
        "token_id": _token_id(token),
        "agent": "w",
        "user_id": "-",
        "session_id": "-",
        "consumer": "",
    }
    # the look is receipted as the served read is, under its own request and consumer
    assert by_request[looked] == {**by_request[served], "request_id": looked, "consumer": "loom-ui"}

    from server.memory.store import receipt_reads

    # a count of served reads takes the one and leaves the look out
    [(counted,)] = ch_client.query(
        "SELECT groupArray(request_id) FROM loom.read_receipts"
        f" WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {receipt_reads.SERVED}",
        parameters={"org": ORG, "ns": ns, **receipt_reads.served_params()},
    ).result_rows
    assert list(counted) == [served]


async def test_two_hundred_concurrent_reads_store_each_requests_own_consumer(
    control_plane_url: str, ch_client: Any
) -> None:
    """The sender carries the rows of many requests in one insert: each row keeps the
    consumer of the request that read it."""
    from loom import Agent

    ns, reads = _ns("many"), 200
    entries = [
        # unrelated text for each key, so no write is folded into another
        {"memory_key": f"k{i}", "value": f"{uuid.uuid4().hex} {i}", "memory_type": "semantic"}
        for i in range(reads)
    ]
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await _read(a, "memory.bulk_set", entries=entries)

        async def stored() -> bool:
            listed = await _read(
                a, "memory.bulk_get", memory_keys=[e["memory_key"] for e in entries]
            )
            return len(listed["results"]) == reads

        await eventually(stored, description="every key is readable")
        answers = await asyncio.gather(
            *(
                _read(a, "memory.get", memory_key=f"k{i}", consumer=f"client-{i}")
                for i in range(reads)
            )
        )
    assert all(answer["found"] for answer in answers)

    def named() -> dict[str, list[str]]:
        # the setup's bulk read named no consumer; each key's own read named one
        return {
            key: [c for c in consumers if c] for key, consumers in _consumers(ch_client, ns).items()
        }

    async def every_read() -> dict[str, list[str]]:
        by_item = named()
        return by_item if sum(len(c) for c in by_item.values()) >= reads else {}

    by_item = await eventually(every_read, max_wait=30.0, description="every read is receipted")
    assert by_item == {f"k{i}": [f"client-{i}"] for i in range(reads)}


async def test_a_row_written_without_the_column_reads_as_no_consumer(ch_client: Any) -> None:
    """A build one release behind inserts a receipt without `consumer`: the row reads as
    naming none, and a count of served reads takes it."""
    from server.memory.domain.read_receipts import MEMORY, Item, Noted
    from server.memory.store import read_receipts as store
    from server.memory.store import receipt_reads

    org, ns = unique_org("read-receipts-older"), _ns("older")
    reader = store.Reader(org=org, operation="memory.get", request_id="older", actor="svc")
    [row] = store.build_rows(reader, [(Item(MEMORY, ns, "k", 3), Noted(3))])
    older = {column: value for column, value in row.items() if column != "consumer"}
    looked = {**row, "request_id": "looked", "consumer": "loom-ui"}
    ch_client.insert(store.TABLE, [list(older.values())], column_names=list(older))
    # the filter is shown to leave a look out of the same count
    ch_client.insert(store.TABLE, [list(looked.values())], column_names=list(looked))

    where = "org = {org:String} AND namespace = {ns:String}"
    stored = ch_client.query(
        f"SELECT request_id, consumer FROM {store.TABLE} WHERE {where} ORDER BY request_id",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert [tuple(r) for r in stored] == [("looked", "loom-ui"), ("older", "")]
    [(served,)] = ch_client.query(
        f"SELECT groupArray(request_id) FROM {store.TABLE}"
        f" WHERE {where} AND {receipt_reads.SERVED}",
        parameters={"org": org, "ns": ns, **receipt_reads.served_params()},
    ).result_rows
    assert list(served) == ["older"]


@pytest.fixture
async def admin(control_plane_url: str, mint_test_token: Any) -> Any:
    """The org's admin, who runs erasures. It sets no timeout, so the erasure ops read for
    the time the server declares for them, which under the Postgres storage authority
    outlasts the SDK's default."""
    from loom import Agent

    token = mint_test_token(org=ORG, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    async with Agent(
        org=ORG,
        namespace=_ns("adm"),
        agent="platform-admin",
        base_url=control_plane_url,
        api_key=token,
    ) as a:
        yield a


@pytest.mark.slow
async def test_a_namespace_erasure_removes_the_namespaces_receipts(
    control_plane_url: str, ch_client: Any, admin: Any
) -> None:
    from loom import Agent

    erased, kept = _ns("gone"), _ns("kept")
    for ns in (erased, kept):
        async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
            await a.memory.set("backup_window", FIRST, memory_type="semantic")
            await a.knowledge.add(SECOND, source_uri=f"doc://{ns}", tags=["runbook"])
            await _read(a, "memory.get", memory_key="backup_window")
            await _read(a, "knowledge.get", source_uri=f"doc://{ns}")

    for ns in (erased, kept):

        async def both_kinds(ns: str = ns) -> list[dict[str, Any]]:
            rows = _receipts(ch_client, ns)
            return rows if {"memory", "document"} <= {r["kind"] for r in rows} else []

        await eventually(both_kinds, description=f"{ns}'s receipts land")

    result = await admin.erasure.request_namespace(erased, requester="ops@example.com")
    assert result["status"] == "completed"
    steps = {s["step"]: s for s in result["steps"]}
    assert steps["read_receipts.delete"]["rows_affected"] >= 2
    assert _receipts(ch_client, erased) == []
    assert {r["kind"] for r in _receipts(ch_client, kept)} == {"memory", "document"}


@pytest.mark.slow
async def test_a_user_erasure_removes_the_reads_the_user_made(
    control_plane_url: str, ch_client: Any, admin: Any
) -> None:
    from loom import Agent

    ns = _ns("user")
    uri = f"doc://runbooks/backup-{uuid.uuid4().hex[:6]}"
    erased, kept = f"alice-{uuid.uuid4().hex[:6]}", f"bob-{uuid.uuid4().hex[:6]}"
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(SECOND, source_uri=uri, tags=["runbook"])
        for user in (erased, kept):
            await a.memory.set(f"editor_{user}", f"{user} edits in a terminal", user_id=user)
            got = await _read(a, "memory.get", memory_key=f"editor_{user}", user_id=user)
            assert got["found"] is True
            # a document's input names no user: the receipt takes the request's
            await _read(a, "knowledge.get", source_uri=uri, user_id=user)

    for user in (erased, kept):

        async def both_kinds(user: str = user) -> list[dict[str, Any]]:
            rows = _receipts(ch_client, ns, user_id=user)
            return rows if {"memory", "document"} <= {r["kind"] for r in rows} else []

        await eventually(both_kinds, description=f"{user}'s receipts land")

    result = await admin.erasure.request_user_id(erased, requester="ops@example.com")
    assert result["status"] == "completed"
    steps = {s["step"]: s for s in result["steps"]}
    assert steps["read_receipts.delete"]["rows_affected"] >= 2
    assert _receipts(ch_client, ns, user_id=erased) == []
    assert sorted(r["item_key"] for r in _receipts(ch_client, ns, user_id=kept)) == sorted(
        [f"editor_{kept}", uri]
    )


def _token_id(token: str) -> str:
    """The id a minted token carries: its `jti` claim."""
    claims = token.split(".")[1]
    return str(json.loads(base64.urlsafe_b64decode(claims + "=" * (-len(claims) % 4)))["jti"])


@pytest.mark.slow
async def test_a_user_erasure_removes_the_reads_made_under_the_users_token(
    control_plane_url: str, ch_client: Any, admin: Any, mint_test_token: Any
) -> None:
    """A read made under a token and as no end user is filed under the token's subject
    and id. Erasing that subject as a user removes it, and leaves another subject's."""
    from loom import Agent

    ns = _ns("token")
    erased, kept = f"dana-{uuid.uuid4().hex[:6]}", f"erin-{uuid.uuid4().hex[:6]}"
    read: dict[str, tuple[str, str]] = {}
    for subject in (erased, kept):
        token = mint_test_token(org=ORG, namespaces=[ns], roles=["writer"], subject=subject)
        async with Agent(
            org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=token
        ) as a:
            await a.memory.set(f"editor_{subject}", f"{subject} edits in a terminal")
            rid = _request_id("token")
            got = await _read(a, "memory.get", request_id=rid, memory_key=f"editor_{subject}")
            assert got["found"] is True
        read[subject] = (rid, _token_id(token))

    for subject, (rid, token_id) in read.items():
        [receipt] = await _landed(ch_client, ns, request_id=rid)
        reader = (receipt["actor"], receipt["token_id"], receipt["user_id"])
        assert reader == (subject, token_id, "-")

    result = await admin.erasure.request_user_id(erased, requester="ops@example.com")
    assert result["status"] == "completed"
    assert _receipts_deleted(result) >= 1
    assert _receipts(ch_client, ns, request_id=read[erased][0]) == []
    assert [r["actor"] for r in _receipts(ch_client, ns, request_id=read[kept][0])] == [kept]


def _receipts_deleted(result: dict[str, Any]) -> int:
    """How many receipts a completed erasure's last run deleted."""
    steps = {s["step"]: s for s in result["steps"]}
    return int(steps["read_receipts.delete"]["rows_affected"])


@pytest.mark.slow
async def test_a_user_who_keeps_reading_is_still_erased(
    control_plane_url: str, ch_client: Any, admin: Any
) -> None:
    """Each read the user makes while the saga runs writes a receipt behind its step. The
    census counts the reads stamped up to the second the erasure was recorded in, so the
    erasure completes and the later receipts stay. A read stamped in that second whose
    receipt lands behind the step is counted once: the erasure then names the table as
    its only residue and completes when it is run again."""
    from loom import Agent

    ns = _ns("busy")
    uri = f"doc://runbooks/backup-{uuid.uuid4().hex[:6]}"
    user = f"carol-{uuid.uuid4().hex[:6]}"
    before, after = _request_id("before"), _request_id("after")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.knowledge.add(SECOND, source_uri=uri, tags=["runbook"])
        await _read(a, "knowledge.get", request_id=before, source_uri=uri, user_id=user)
        await _landed(ch_client, ns, request_id=before)
        erased = asyncio.Event()

        async def keep_reading() -> list[str]:
            """Read until the erasure answers: the request id of each read, in order."""
            made: list[str] = []
            while not erased.is_set():
                made.append(_request_id("busy"))
                await _read(a, "knowledge.get", request_id=made[-1], source_uri=uri, user_id=user)
                await asyncio.sleep(0.05)
            return made

        reader = asyncio.create_task(keep_reading())
        try:
            result = await admin.erasure.request_user_id(user, requester="ops@example.com")
        finally:
            erased.set()
            made = await reader
        if result["status"] != "completed":  # a failed run lists its residue and no steps
            assert set(result["residue"]) == {"loom.read_receipts"}, result

            async def erased_again() -> dict[str, Any] | None:
                """One more run, recorded at a later second: its result once it completes."""
                again = await admin.erasure.request_user_id(user, requester="ops@example.com")
                if again["status"] == "completed":
                    return again
                assert set(again["residue"]) == {"loom.read_receipts"}, again
                return None

            # The reads have stopped. The process that served the last one has sent every
            # receipt of its own once that one has landed; another process may still hold
            # one for a send interval, and a run that finds it behind its step is run again.
            await _landed(ch_client, ns, request_id=made[-1])
            result = await eventually(
                erased_again, max_wait=60.0, interval=1.0, description="the erasure completes"
            )
        await _read(a, "knowledge.get", request_id=after, source_uri=uri, user_id=user)

    assert made
    assert (result["status"], result["residue_count"]) == ("completed", 0)
    assert _receipts_deleted(result) >= 1
    # the read made before the erasure is gone; one made after it is the user's new activity
    [kept] = await _landed(ch_client, ns, request_id=after)
    assert kept["user_id"] == user
    assert _receipts(ch_client, ns, request_id=before) == []


@pytest_asyncio.fixture
async def receipts_switch(control_plane_url: str) -> AsyncIterator[httpx.AsyncClient]:
    """An admin client for the live setting; the override is cleared afterwards."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10.0, headers=headers) as c:
        try:
            yield c
        finally:
            clear = {"name": "read_receipts_enabled", "clear": True}
            cleared = await c.post("/v1/admin/settings.set", json=clear)
            if "no override to reset" not in cleared.text:  # the test left one set
                assert cleared.status_code == 200, cleared.text
                await overrides_adopted()  # every process writes receipts for the next test


async def test_with_receipts_off_a_read_still_answers_and_writes_none(
    control_plane_url: str, ch_client: Any, receipts_switch: httpx.AsyncClient
) -> None:
    from loom import Agent

    ns = _ns("off")
    async with Agent(org=ORG, namespace=ns, agent="w", base_url=control_plane_url) as a:
        await a.memory.set("while_off", FIRST, memory_type="semantic")
        await a.memory.set("while_on", SECOND, memory_type="semantic")

        off = {"name": "read_receipts_enabled", "value": False}
        assert (await receipts_switch.post("/v1/admin/settings.set", json=off)).status_code == 200
        await overrides_adopted()
        got = await _read(a, "memory.get", memory_key="while_off")
        assert got["found"] is True and got["value"] == FIRST

        on = {"name": "read_receipts_enabled", "clear": True}
        assert (await receipts_switch.post("/v1/admin/settings.set", json=on)).status_code == 200
        await overrides_adopted()
        await _read(a, "memory.get", memory_key="while_on")

    # the later read's receipt has landed, so the earlier one would have by now
    await _landed(ch_client, ns, item_key="while_on")
    assert _receipts(ch_client, ns, item_key="while_off") == []
