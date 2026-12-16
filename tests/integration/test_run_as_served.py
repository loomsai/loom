"""run.reliance with `include_content`: what a run was served, as it was then, beside
what each item says now.

A run that read a key still reads the text it was served after the key is edited or
deleted, with today's state beside it. The history names a revision by its hash, then
its version, then the nearest version of one writer's key, and otherwise returns no
text. A run with no receipt, and one that began before the namespace kept receipts, are
never complete. A redacted version is its marker, a high-sensitivity key and an
erased one return no text. A document returns the passages of the ingestion the run
read and a skill the revision it read, each under its own removal rules. A request id
finds one request's items, `keys` reaches an item a cut answer left out, a read about a
past time marks its receipts with the record time it answered for, `run.list` finds the
runs an item was served to, and the read writes nothing.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import past_rate_limit, unique_org  # noqa: E402
from tests.integration._skills import Space  # noqa: E402
from tests.integration.test_past_time_documents import (  # noqa: E402
    GIRAFFES,
    HERONS,
    _quiet_instant,
)
from tests.integration.test_past_time_documents import _Space as _Documents  # noqa: E402
from tests.integration.test_past_time_get import (  # noqa: E402
    AGENT,
    _ledger_row,
    _ledger_version,
    _now,
    _put,
    _register,
    _stamp_head_deleted,
    admin,  # noqa: F401 — the fixture, used by name
    client,  # noqa: F401 — the fixture, used by name
    me,  # noqa: F401 — the fixture, used by name
)
from tests.integration.test_past_time_search import _just_after, _set  # noqa: E402
from tests.integration.test_past_time_shared import _share  # noqa: E402
from tests.integration.test_past_time_skills import _hours_ago, _Skill  # noqa: E402
from tests.integration.test_read_receipts import _landed as _landed_in  # noqa: E402
from tests.integration.test_read_receipts import _read  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("run-as-served")
FIRST = "the orders cluster keeps seven daily snapshots"
SECOND = "the orders cluster keeps fourteen daily snapshots"

_COLUMNS = ["ts", "org", "namespace", "kind", "item_key", "version", "content_sha256", "run_id"]


def _ns(label: str) -> str:
    return f"ras-{label}-{uuid.uuid4().hex[:6]}"


def _agent(control_plane_url: str, ns: str, agent: str = "w") -> Any:
    from loom import Agent

    return Agent(org=ORG, namespace=ns, agent=agent, base_url=control_plane_url)


async def _landed(ch: Any, namespace: str, **equals: Any) -> list[dict[str, Any]]:
    return await _landed_in(ch, namespace, ORG, **equals)


async def _stored(ch: Any, namespace: str, key: str, agent: str = "w") -> tuple[int, str]:
    """The version and content hash of the live row `agent` holds under `key`, once
    ClickHouse holds it."""

    async def row() -> list[tuple[int, str]]:
        return list(
            ch.query(
                "SELECT version, toString(content_sha256) FROM loom.memory FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                " AND memory_key = {key:String} AND agent = {agent:String}"
                " AND tombstoned_at IS NULL",
                parameters={"org": ORG, "ns": namespace, "key": key, "agent": agent},
            ).result_rows
        )

    [(version, sha256)] = await eventually(row, description=f"loom.memory holds {key}")
    return int(version), str(sha256)


async def _begin(agent: Any) -> str:
    return str((await agent.run.begin(goal="answer a retention question"))["run_id"])


def _store(ch: Any, ns: str, run: str, rows: list[tuple[str, int, str]], at: datetime) -> None:
    """Receipts of memory keys in `ns` under `run`: (key, version, hash) each."""
    ch.insert(
        "loom.read_receipts",
        [[at, ORG, ns, "memory", key, version, sha256, run] for key, version, sha256 in rows],
        column_names=_COLUMNS,
    )


async def _as_served(agent: Any, run: str, items: int, **more: Any) -> dict[str, Any]:
    """The run's answer with content once it lists `items` items: a receipt is written
    after its answer."""

    async def answer() -> dict[str, Any]:
        got: dict[str, Any] = await agent.run.reliance(run, include_content=True, **more)
        return got if len(got["items"]) >= items else {}

    return await eventually(answer, description=f"{items} items of {run} are listed")


def _by_key(answer: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["key"]: item for item in answer["items"]}


def _receipts_kept(ch: Any, org: str, namespace: str) -> None:
    """Stores a receipt stamped a minute ago. A run opened after this call began in a
    namespace that kept receipts, so its answer can be complete whichever second its own
    receipts land in."""
    earlier = [_now() - timedelta(minutes=1), org, namespace, "memory", "earlier", 1, "", ""]
    ch.insert("loom.read_receipts", [earlier], column_names=_COLUMNS)


def _gaps(answer: dict[str, Any]) -> set[tuple[str, str]]:
    return {(gap["kind"], gap["reason"]) for gap in answer["coverage"]["gaps"]}


async def test_served_text_by_hash(control_plane_url: str) -> None:
    ns = _ns("hash")
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        run = await _begin(a)
        got = await _read(a, "memory.get", run, memory_key="snapshots")
        await a.memory.set("snapshots", SECOND, memory_type="semantic")
        today = await a.memory.get("snapshots")
        answer = await _as_served(a, run, 1)

    [item] = answer["items"]
    [revision] = item["revisions"]
    assert (revision["match"], revision["past_time"]) == ("hash", False)
    served = revision["served"]
    assert (served["value"], served["version"]) == (FIRST, str(got["version"]))
    assert (served["since"], served["withheld"]) == ("changed", "")
    assert served["superseded_at"] is not None and served["recorded_at"] is not None
    # Today's state stands beside it: the value is given because it changed.
    assert item["now"]["found"] is True
    assert (item["now"]["value"], item["now"]["version"]) == (SECOND, str(today["version"]))
    kinds = {k["kind"]: k["level"] for k in answer["coverage"]["kinds"]}
    assert kinds["receipts"] == "identified" and kinds["memory"] == "exact"


async def test_now_stands_beside_served(control_plane_url: str) -> None:
    """An unchanged, an edited and a deleted key, and one deleted and written again:
    the text the run read is returned for each, with what happened since."""
    ns = _ns("now")
    keys = ("unchanged", "edited", "deleted", "rewritten")
    async with _agent(control_plane_url, ns) as a:
        for key in keys:
            await a.memory.set(key, f"{FIRST} ({key})", memory_type="semantic")
        run = await _begin(a)
        for key in keys:
            await _read(a, "memory.get", run, memory_key=key)
        await a.memory.set("edited", SECOND, memory_type="semantic")
        await a.memory.delete("deleted")
        await a.memory.delete("rewritten")
        await a.memory.set("rewritten", f"{SECOND} (again)", memory_type="semantic")
        answer = await _as_served(a, run, 4)

    items = _by_key(answer)
    served = {key: item["revisions"][0]["served"] for key, item in items.items()}
    assert {key: s["value"] for key, s in served.items()} == {
        key: f"{FIRST} ({key})" for key in keys
    }
    # A key that holds a value today is judged against it, whatever was deleted between.
    assert {key: s["since"] for key, s in served.items()} == {
        "unchanged": "current",
        "edited": "changed",
        "deleted": "deleted",
        "rewritten": "changed",
    }
    assert {key: item["now"]["found"] for key, item in items.items()} == {
        "unchanged": True,
        "edited": True,
        "deleted": False,
        "rewritten": True,
    }
    # Today's value is read only for an item that changed since.
    assert items["unchanged"]["now"]["value"] is None
    assert items["edited"]["now"]["value"] == SECOND
    assert items["deleted"]["now"]["value"] is None
    assert items["rewritten"]["now"]["value"] == f"{SECOND} (again)"


async def test_ladder_version_then_nearest_then_none(
    control_plane_url: str, ch_client: Any
) -> None:
    """Receipts with no hash, with a version the history does not hold, and with
    neither; a version between two writers' rows of one key; and the version of a
    shared copy, which the memory history does not hold, of a key no agent wrote and
    of a key one agent wrote too."""
    ns = _ns("ladder")
    copy = "the orders cluster is restored from the newest snapshot"
    shared = _share(ch_client, {"org": ORG, "namespace": ns}, "shared_copy", copy, _hours_ago(3))
    beside = _share(ch_client, {"org": ORG, "namespace": ns}, "copy_and_row", copy, _hours_ago(3))
    async with _agent(control_plane_url, ns) as a, _agent(control_plane_url, ns, "other") as b:
        for key in ("by_version", "by_nearest", "by_nothing"):
            await a.memory.set(key, f"{FIRST} ({key})", memory_type="semantic")
        await a.memory.set("copy_and_row", SECOND, memory_type="semantic")
        await a.memory.set("two_writers", FIRST, memory_type="semantic")
        await b.memory.set("two_writers", SECOND, memory_type="semantic")
        version = {
            key: (await _stored(ch_client, ns, key))[0]
            for key in ("by_version", "by_nearest", "by_nothing")
        }
        theirs = (await _stored(ch_client, ns, "two_writers", agent="other"))[0]
        run = await _begin(a)
        _store(
            ch_client,
            ns,
            run,
            [
                ("by_version", version["by_version"], ""),
                ("by_nearest", version["by_nearest"] + 5, ""),
                ("by_nothing", 0, ""),
                ("never_held", 7, ""),
                ("two_writers", theirs + 5, ""),
                ("shared_copy", shared, ""),
                ("copy_and_row", beside, ""),
            ],
            datetime.now(UTC).replace(microsecond=0),
        )
        answer = await _as_served(a, run, 7)

    items = _by_key(answer)
    assert {key: item["revisions"][0]["match"] for key, item in items.items()} == {
        "by_version": "version",
        "by_nearest": "nearest_version",
        # A receipt with neither a hash nor a version names no revision.
        "by_nothing": "none",
        "never_held": "none",
        # Two writers hold the key below that version: a wrong text is worse than none.
        "two_writers": "none",
        # The memory history holds no such version: the shared copy at it answers.
        "shared_copy": "version",
        "copy_and_row": "version",
    }
    assert items["by_version"]["revisions"][0]["served"]["value"] == f"{FIRST} (by_version)"
    assert items["by_nearest"]["revisions"][0]["served"]["value"] == f"{FIRST} (by_nearest)"
    for key in ("by_nothing", "never_held", "two_writers"):
        assert items[key]["revisions"][0]["served"] is None
    # The item is listed with what it says today, though no revision of it is named.
    assert items["by_nothing"]["revisions"][0]["versions"] == []
    assert items["by_nothing"]["now"]["found"] is True
    copied = items["shared_copy"]["revisions"][0]["served"]
    assert (copied["value"], copied["version"], copied["since"]) == (copy, str(shared), "current")
    assert items["shared_copy"]["now"] == {
        "found": True,
        "version": str(shared),
        "recorded_at": copied["recorded_at"],
        "value": None,
        "withheld": "",
    }
    # One agent holds a row of the key too. The run read the copy, so the copy of
    # today stands beside it, not that agent's row.
    both = items["copy_and_row"]
    assert both["revisions"][0]["served"]["value"] == copy
    assert (both["now"]["version"], both["now"]["value"]) == (str(beside), None)
    kinds = {k["kind"]: k["level"] for k in answer["coverage"]["kinds"]}
    assert kinds["memory"] == "identified"
    assert answer["coverage"]["complete"] is False
    [gap] = [g for g in answer["coverage"]["gaps"] if g["kind"] == "memory"]
    assert (gap["reason"], gap["count"]) == ("not_recorded", 3)


async def test_not_recorded_is_not_shown_as_not_served(control_plane_url: str) -> None:
    """A run with no receipt in a namespace that kept none before it began."""
    ns = _ns("none")
    async with _agent(control_plane_url, ns) as a:
        run = await _begin(a)
        plain = await a.run.reliance(run)
        with_content = await a.run.reliance(run, include_content=True)

    for answer in (plain, with_content):
        assert (answer["found"], answer["items"]) == (True, [])
        assert answer["coverage"]["complete"] is False
        assert _gaps(answer) >= {
            ("receipts", "not_recorded"),
            ("receipts", "before_retained_history"),
        }


async def test_lookup_by_request_id(control_plane_url: str, ch_client: Any) -> None:
    ns = _ns("request")
    request_id = f"ras-{uuid.uuid4().hex[:12]}"
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        await a.memory.set("other", SECOND, memory_type="semantic")
        await _read(a, "memory.get", request_id=request_id, memory_key="snapshots")
        await _read(a, "memory.get", memory_key="other")
        await _landed(ch_client, ns, request_id=request_id)
        answer = await a.run.reliance(request_id=request_id, include_content=True)
        unknown = await a.run.reliance(request_id=f"ras-{uuid.uuid4().hex[:12]}")

    assert answer["found"] is True
    [item] = answer["items"]
    assert (item["key"], item["state"]) == ("snapshots", "returned")
    assert item["revisions"][0]["served"]["value"] == FIRST
    # A request has no start: the receipts' own retention is not judged.
    assert ("receipts", "before_retained_history") not in _gaps(answer)
    assert (unknown["found"], unknown["items"]) == (False, [])
    assert unknown["coverage"]["complete"] is False


async def test_run_id_and_request_id_together_refused(control_plane_url: str) -> None:
    body = {"org": ORG, "namespace": _ns("both")}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=30) as c:
        both = await c.post("/v1/run.reliance", json={**body, "run_id": "r", "request_id": "q"})
        neither = await c.post("/v1/run.reliance", json=body)
        widened = await c.post(
            "/v1/run.reliance", json={**body, "request_id": "q", "namespaces": ["other"]}
        )
    assert (both.status_code, neither.status_code, widened.status_code) == (422, 422, 422)


async def test_keys_filter_reaches_an_item_past_the_cap(
    control_plane_url: str, ch_client: Any
) -> None:
    ns = _ns("keys")
    async with _agent(control_plane_url, ns) as a:
        run = await _begin(a)
        now = datetime.now(UTC).replace(microsecond=0)
        _store(ch_client, ns, run, [("oldest", 3, "")], now - timedelta(seconds=30))
        _store(ch_client, ns, run, [(f"item-{n:03d}", 3, "") for n in range(210)], now)
        cut = await _as_served(a, run, 200)

        async def named() -> dict[str, Any]:
            got: dict[str, Any] = await a.run.reliance(run, include_content=True, keys=["oldest"])
            return got if got["items"] else {}

        reached = await eventually(named, description="the named item is listed")

    assert cut["truncated"] is True and len(cut["items"]) == 200
    assert "oldest" not in _by_key(cut)
    assert ("receipts", "cut") in _gaps(cut)
    assert [item["key"] for item in reached["items"]] == ["oldest"]
    assert reached["truncated"] is False


_KEY_OPS = ("memory.get", "memory.get_by_id", "memory.bulk_get")
_SEARCH_OPS = ("memory.search", "memory.ask", "search.query")
_MARKED_OPS = (*_KEY_OPS, *_SEARCH_OPS, "knowledge.search", "knowledge.get", "skill.get")


async def _sent(
    base: str, op: str, body: dict[str, Any], request_id: str, token: str = "", run: str = ""
) -> dict[str, Any]:
    """One op under `request_id`, as `token` when given and in `run` when it names one."""
    headers = {"X-Request-Id": request_id}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if run:
        headers["X-Loom-Run-Id"] = run
    async with httpx.AsyncClient(base_url=base, timeout=120) as c:
        r = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=body, headers=headers))
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
    return dict(r.json())


@dataclass
class _Reads:
    """One item with two revisions, and the read of each: the body that reads it at
    `at`, when it held the first, and the body that reads it today."""

    org: str
    namespace: str
    kind: str
    key: str
    then: dict[str, Any]
    today: dict[str, Any]
    at: datetime
    # The (version, content hash) a receipt of each revision holds.
    first: tuple[int, str]
    second: tuple[int, str]
    token: str = ""


async def _memory_reads(op: str, c: httpx.AsyncClient, me: dict[str, str], ch: Any) -> _Reads:  # noqa: F811
    """A key written twice through the API, read by `op`."""
    key = "snapshots"
    v1 = await _set(c, me, key, FIRST)
    v2 = await _set(c, me, key, SECOND)
    scope = {"org": me["org"], "ns": me["namespace"], "key": key}

    async def versions() -> dict[int, str]:
        held = {
            int(version): str(sha256)
            for version, sha256 in ch.query(
                "SELECT version, toStringCutToZero(content_sha256) FROM loom.memory_versions"
                " FINAL WHERE org = {org:String} AND namespace = {ns:String}"
                " AND memory_key = {key:String}",
                parameters=scope,
            ).result_rows
        }
        return held if {v1, v2} <= set(held) else {}

    sha256 = await eventually(versions, description="the history holds both versions")
    named = {"org": me["org"], "namespace": me["namespace"]}
    words = "orders cluster keeps {} daily snapshots"
    if op == "memory.get_by_id":
        [(memory_id,)] = ch.query(
            "SELECT toString(memory_id) FROM loom.memory FINAL WHERE org = {org:String}"
            " AND namespace = {ns:String} AND memory_key = {key:String}",
            parameters=scope,
        ).result_rows
        then = today = {"org": me["org"], "memory_id": memory_id}
    elif op == "memory.get":
        then = today = {**named, "agent": AGENT, "memory_key": key}
    elif op == "memory.bulk_get":
        then = today = {**named, "agent": AGENT, "memory_keys": [key]}
    else:
        agent = {} if op == "search.query" else {"agent": AGENT}
        then = {**named, **agent, "query": words.format("seven")}
        today = {**named, **agent, "query": words.format("fourteen")}
    return _Reads(
        me["org"],
        me["namespace"],
        "memory",
        key,
        then,
        today,
        _just_after(v1),
        (v1, sha256[v1]),
        (v2, sha256[v2]),
        me["token"],
    )


async def _document_reads(op: str, base: str) -> _Reads:
    """A document written twice, read by `op`."""
    space, uri = _Documents(base), f"doc://marked/{uuid.uuid4().hex[:6]}"
    await space.call("knowledge.add", source_uri=uri, content=GIRAFFES, title="first")
    at = await _quiet_instant()
    await space.call("knowledge.upsert", source_uri=uri, content=HERONS, title="second")
    named = {"org": space.org, "namespace": space.ns}
    if op == "knowledge.get":
        then = today = {**named, "source_uri": uri}
    else:
        then = {**named, "query": "teal giraffes north ridge"}
        today = {**named, "query": "ochre herons nest weir"}
    return _Reads(space.org, space.ns, "document", uri, then, today, at, (1, ""), (2, ""))


def _skill_reads(base: str, ch: Any) -> _Reads:
    """A skill with two published revisions, read by `skill.get`."""
    space = Space(base, "ras-marked")
    skill = _Skill(space, ch)
    skill.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    skill.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    body = {"org": space.org, "namespace": space.ns, "name": skill.name}
    return _Reads(
        space.org,
        space.ns,
        "skill",
        skill.name,
        body,
        body,
        _hours_ago(6),
        (1, skill.sha[1]),
        (2, skill.sha[2]),
        space.token("sa:writer"),
    )


@pytest.mark.parametrize("op", _MARKED_OPS)
async def test_past_time_read_receipt_is_marked(
    control_plane_url: str,
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
    op: str,
) -> None:
    """A read at a record time leaves a receipt of the revision held then, stamped with
    the record time the answer names; a read with no time field leaves a zero. Fails
    when `as_of_ns` is not the answer's record time, when the version or the hash is
    not that of the revision at that time, or when a read of today is stamped."""
    from server.core.past_time import record_bound_ns

    if op.startswith("knowledge."):
        reads = await _document_reads(op, control_plane_url)
    elif op == "skill.get":
        reads = _skill_reads(control_plane_url, ch_client)
    else:
        reads = await _memory_reads(op, client, me, ch_client)
    marked_id, plain_id = (f"ras-{kind}-{uuid.uuid4().hex[:8]}" for kind in ("at", "now"))
    at = await _sent(
        control_plane_url,
        op,
        {**reads.then, "known_as_of": reads.at.isoformat()},
        marked_id,
        reads.token,
    )
    await _sent(control_plane_url, op, reads.today, plain_id, reads.token)

    async def receipts(request_id: str) -> list[dict[str, Any]]:
        rows = await _landed_in(ch_client, reads.namespace, reads.org, request_id=request_id)
        assert {(r["kind"], r["item_key"], r["operation"]) for r in rows} == {
            (reads.kind, reads.key, op)
        }, rows
        return rows

    def stamps(request_id: str) -> set[int]:
        return {
            int(as_of_ns)
            for (as_of_ns,) in ch_client.query(
                "SELECT as_of_ns FROM loom.read_receipts WHERE org = {org:String}"
                " AND namespace = {ns:String} AND request_id = {rid:String}",
                parameters={"org": reads.org, "ns": reads.namespace, "rid": request_id},
            ).result_rows
        }

    marked, plain = await receipts(marked_id), await receipts(plain_id)
    block = at["history_coverage" if op == "knowledge.get" else "coverage"]
    known_as_of = datetime.fromisoformat(block["known_as_of"])
    assert stamps(marked_id) == {record_bound_ns(known_as_of)} == {record_bound_ns(reads.at)}
    assert stamps(plain_id) == {0}
    # The revision each read held: the one at the record time asked, and today's.
    assert {(r["version"], r["content_sha256"]) for r in marked} == {reads.first}
    assert {(r["version"], r["content_sha256"]) for r in plain} == {reads.second}
    if reads.kind == "document":
        assert max(r["doc_version"] for r in marked) < min(r["doc_version"] for r in plain)


async def test_a_marked_revision_reads_past_time_in_the_runs_answer(
    control_plane_url: str, ch_client: Any
) -> None:
    """A run that read one revision as recorded then and another as current lists the
    first as a past-time read and the second as not."""
    ns = _ns("mark")
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        version, _ = await _stored(ch_client, ns, "snapshots")
        then = datetime.now(UTC)
        await a.memory.set("snapshots", SECOND, memory_type="semantic")
        newest, _ = await _stored(ch_client, ns, "snapshots")
        run = await _begin(a)
        await _read(a, "memory.get", run, memory_key="snapshots", known_as_of=then.isoformat())
        await _read(a, "memory.get", run, memory_key="snapshots")

        async def both() -> dict[str, Any]:
            got: dict[str, Any] = await a.run.reliance(run, include_content=True)
            return got if got["items"] and len(got["items"][0]["revisions"]) == 2 else {}

        answer = await eventually(both, description="both revisions are listed")

    [item] = answer["items"]
    assert [(r["versions"], r["past_time"]) for r in item["revisions"]] == [
        ([str(newest)], False),
        ([str(version)], True),
    ]
    assert [r["served"]["value"] for r in item["revisions"]] == [SECOND, FIRST]


async def test_run_list_by_served_key(control_plane_url: str, ch_client: Any) -> None:
    ns = _ns("list")
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        await a.memory.set("other", SECOND, memory_type="semantic")
        served, unserved = await _begin(a), await _begin(a)
        await _read(a, "memory.get", served, memory_key="snapshots")
        await _read(a, "memory.get", unserved, memory_key="other")
        await _landed(ch_client, ns, run_id=served)
        await _landed(ch_client, ns, run_id=unserved)
        listed = await a.run.list(served_key="snapshots")
        unknown = await a.run.list(served_key="never_written")
        as_document = await a.run.list(served_key="snapshots", served_kind="document")

    assert [run["run_id"] for run in listed["runs"]] == [served]
    assert listed["coverage"]["complete"] is True
    assert {k["kind"] for k in listed["coverage"]["kinds"]} == {"receipts"}
    for answer in (unknown, as_document):
        assert (answer["runs"], answer["total"]) == ([], 0)
        assert answer["coverage"] is not None


async def test_a_cut_list_of_served_runs_keeps_the_same_runs_on_every_read(ch_client: Any) -> None:
    """More runs than a list by served item keeps were served one item in the same
    second. The list is cut and keeps the runs first by id, whatever order their
    receipts were written in. Fails when the statement orders by the stamp alone, which
    leaves the runs the cut keeps to the order ClickHouse returns them in."""
    from server.core.ch import CHClient
    from server.tasks.store.runs import SERVED_RUNS, runs_served

    ns, stamp = _ns("many-runs"), _now()
    runs = [f"r-{n:05d}" for n in range(SERVED_RUNS + 50)]
    receipts = [[stamp, ORG, ns, "memory", "read-by-many", 1, "", run] for run in reversed(runs)]
    ch_client.insert("loom.read_receipts", receipts, column_names=_COLUMNS)
    store = CHClient()
    await store.connect()
    try:
        kept, cut = await runs_served(store, ORG, ns, "memory", "read-by-many")
    finally:
        await store.disconnect()
    assert cut is True
    assert kept == runs[:SERVED_RUNS]


async def test_reliance_writes_nothing(control_plane_url: str, ch_client: Any) -> None:
    ns = _ns("reads")
    request_id = f"ras-{uuid.uuid4().hex[:12]}"
    async with _agent(control_plane_url, ns) as a:
        await a.memory.set("snapshots", FIRST, memory_type="semantic")
        run = await _begin(a)
        await _read(a, "memory.get", run, memory_key="snapshots")
        await _as_served(a, run, 1)
        before = len(await _landed(ch_client, ns, run_id=run))
        answer = await _read(
            a, "run.reliance", request_id=request_id, run_id=run, include_content=True
        )
    assert answer["items"][0]["revisions"][0]["served"]["value"] == FIRST

    ch_client.command("SYSTEM FLUSH LOGS query_log")
    kinds = [
        str(kind)
        for (kind,) in ch_client.query(
            "SELECT query_kind FROM system.query_log WHERE type = 'QueryFinish'"
            " AND event_date >= yesterday() AND position(log_comment, {rid:String}) > 0",
            parameters={"rid": request_id},
        ).result_rows
    ]
    # The request's statements are found by its id, and none of them writes.
    assert kinds and set(kinds) == {"Select"}
    # The read of a run's receipts leaves no receipt of its own.
    assert len(await _landed(ch_client, ns, run_id=run)) == before


async def test_older_build_writes_zero(control_plane_url: str, ch_client: Any) -> None:
    """A build one release behind inserts a receipt without `as_of_ns`: the row reads as
    a current read."""
    from server.memory.domain.read_receipts import MEMORY, Item, Noted
    from server.memory.store import read_receipts as store

    ns = _ns("older")
    async with _agent(control_plane_url, ns) as a:
        run = await _begin(a)
        reader = store.Reader(org=ORG, operation="memory.get", request_id="older", run_id=run)
        [row] = store.build_rows(reader, [(Item(MEMORY, ns, "k", 3), Noted(3))])
        older = {column: value for column, value in row.items() if column != "as_of_ns"}
        ch_client.insert(store.TABLE, [list(older.values())], column_names=list(older))
        answer = await _as_served(a, run, 1)

    [(as_of_ns,)] = ch_client.query(
        f"SELECT as_of_ns FROM {store.TABLE} WHERE org = {{org:String}}"
        " AND namespace = {ns:String}",
        parameters={"org": ORG, "ns": ns},
    ).result_rows
    assert as_of_ns == 0
    [item] = answer["items"]
    assert [(r["versions"], r["past_time"]) for r in item["revisions"]] == [(["3"], False)]


async def test_a_cut_list_keeps_the_current_read_of_its_lowest_version(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """An item holds as many versions as an answer lists, and the lowest was read as a
    current read, which recorded no hash, and by a read about a past time, which
    recorded one: one receipt more than the answer keeps. The answer is cut and lists
    every version, the lowest as a current read. Fails when the cut keeps the version's
    past-time receipt and drops its current one, so a version the run read as it stood
    reads `past_time`."""
    from server.tasks.store.runs import RECEIPT_PAIRS

    begun = await client.post(
        "/v1/run.begin", json={**_scope(me), "agent": "writer", "goal": "read"}
    )
    assert begun.status_code == 200, begun.text
    run = str(begun.json()["run_id"])
    lowest = 1_780_000_000_000_000_000
    row = [_now(), me["org"], me["namespace"], "memory", "read-often"]
    receipts = [[*row, lowest + n, "", run, 0] for n in range(RECEIPT_PAIRS)]
    receipts.append([*row, lowest, "ab" * 32, run, lowest])
    ch_client.insert("loom.read_receipts", receipts, column_names=[*_COLUMNS, "as_of_ns"])

    async def answer() -> dict[str, Any]:
        r = await client.post("/v1/run.reliance", json={**_scope(me), "run_id": run})
        assert r.status_code == 200, r.text
        got: dict[str, Any] = r.json()
        return got if got["items"] and got["truncated"] else {}

    got = await eventually(answer, description=f"the receipts of {run} are listed")
    [item] = got["items"]
    listed = [(r["versions"], r["past_time"]) for r in item["revisions"]]
    assert listed == [([str(lowest + n)], False) for n in range(RECEIPT_PAIRS - 1, -1, -1)]


async def test_the_receipts_kept_check_reads_no_newer_receipt(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A run began before its namespace kept a receipt, and the namespace holds many
    newer ones, written with an older receipt of another namespace so that no part is
    skipped whole by its stamps. The answer lists `before_retained_history`, and the
    statement that decides it reads under half of the namespace's receipts: the index
    granules at the ends of the namespace's range, which hold other namespaces' older
    receipts, and one a part beside them. Fails when that statement takes the stamp of
    every receipt the namespace holds."""
    begun = await client.post(
        "/v1/run.begin", json={**_scope(me), "agent": "writer", "goal": "read"}
    )
    assert begun.status_code == 200, begun.text
    run = str(begun.json()["run_id"])
    since = ch_client.query("SELECT now64(6)").result_rows[0][0]
    newer = 100_000
    ch_client.command(
        "INSERT INTO loom.read_receipts"
        " (ts, org, namespace, kind, item_key, version, content_sha256, run_id)"
        " SELECT now() + 2 + number % 60, {org:String}, {ns:String}, 'memory',"
        " concat('key/', leftPad(toString(number), 7, '0')), 1, '', 'another-run'"
        " FROM numbers({newer:UInt32})"
        " UNION ALL SELECT now() - 3600, {org:String}, {other:String}, 'memory', 'older', 1, '', ''",
        parameters={
            "org": me["org"],
            "ns": me["namespace"],
            "other": f"{me['namespace']}-older",
            "newer": newer,
        },
    )

    r = await client.post("/v1/run.reliance", json={**_scope(me), "run_id": run})
    assert r.status_code == 200, r.text
    assert ("receipts", "before_retained_history") in _gaps(r.json())
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    read = ch_client.query(
        "SELECT read_rows FROM system.query_log"
        " WHERE type = 'QueryFinish' AND startsWith(log_comment, 'run.reliance')"
        " AND position(query, {org:String}) > 0 AND position(query, 'AS kept') > 0"
        " AND query_start_time_microseconds >= {since:DateTime64(6)}",
        parameters={"org": me["org"], "since": since},
    ).result_rows
    assert read and all(int(rows) < newer // 2 for (rows,) in read), read


async def _served_of(
    client: httpx.AsyncClient,  # noqa: F811 — the fixture's value
    me: dict[str, str],  # noqa: F811
    ch: Any,
    receipts: list[tuple[str, int, str]],
) -> dict[str, Any]:
    """The answer with content for a run opened in the caller's namespace with
    `receipts` (key, version, hash) under it."""
    scope = {"org": me["org"], "namespace": me["namespace"]}
    _receipts_kept(ch, me["org"], me["namespace"])
    begun = await client.post("/v1/run.begin", json={**scope, "agent": "writer", "goal": "read"})
    assert begun.status_code == 200, begun.text
    run = begun.json()["run_id"]
    ch.insert(
        "loom.read_receipts",
        [
            [_now(), me["org"], me["namespace"], "memory", key, version, sha256, run]
            for key, version, sha256 in receipts
        ],
        column_names=_COLUMNS,
    )

    async def answer() -> dict[str, Any]:
        r = await client.post(
            "/v1/run.reliance", json={**scope, "run_id": run, "include_content": True}
        )
        assert r.status_code == 200, r.text
        got: dict[str, Any] = r.json()
        return got if len(got["items"]) >= len(receipts) else {}

    return await eventually(answer, description=f"the receipts of {run} are listed")


async def test_redacted_since_is_a_marker(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """The version a run read was redacted: the marker stands for the text, and the
    text of the version before it is not returned in its place."""
    t1, t2 = _now() - timedelta(hours=3), _now() - timedelta(hours=2)
    _put(ch_client, me, "scrubbed", FIRST, t1)
    version = _put(
        ch_client, me, "scrubbed", "", t2, created_at=t1, redacted_at=t2, redaction_reason="pii"
    )
    answer = await _served_of(client, me, ch_client, [("scrubbed", version, "")])

    [revision] = answer["items"][0]["revisions"]
    served = revision["served"]
    assert revision["match"] == "version" and served["value"] is None
    assert served["redaction_reason"] == "pii" and served["redacted_at"] is not None
    assert FIRST not in json.dumps(answer)


def _scope(me: dict[str, str]) -> dict[str, str]:  # noqa: F811
    return {"org": me["org"], "namespace": me["namespace"]}


async def _run_with(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch: Any,
    receipts: list[tuple[str, int, str]],
) -> str:
    """A run opened in the caller's namespace with `receipts` (key, version, hash) under
    it, once the run's answer lists them."""
    _receipts_kept(ch, me["org"], me["namespace"])
    begun = await client.post(
        "/v1/run.begin", json={**_scope(me), "agent": "writer", "goal": "read"}
    )
    assert begun.status_code == 200, begun.text
    run = str(begun.json()["run_id"])
    ch.insert(
        "loom.read_receipts",
        [
            [_now(), me["org"], me["namespace"], "memory", key, version, sha256, run]
            for key, version, sha256 in receipts
        ],
        column_names=_COLUMNS,
    )

    async def listed() -> bool:
        return len((await _content_of(client, me, run))["items"]) >= len(receipts)

    await eventually(listed, description=f"the receipts of {run} are listed")
    return run


async def _content_of(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    run: str,
) -> dict[str, Any]:
    r = await client.post(
        "/v1/run.reliance", json={**_scope(me), "run_id": run, "include_content": True}
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


async def test_high_key_is_withheld_and_readable_by_key_with_audit(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A key that holds a high-sensitivity version returns no text here, then or now,
    and the read leaves no sensitive-read audit row; the read by key at that version
    returns the text and leaves one."""
    secret = "4111 1111 1111 1111"
    version = _put(ch_client, me, "card", secret, _now() - timedelta(hours=3), sensitivity="high")
    answer = await _served_of(client, me, ch_client, [("card", version, "")])

    [item] = answer["items"]
    served = item["revisions"][0]["served"]
    assert (served["withheld"], served["value"]) == ("high", None)
    assert (item["now"]["withheld"], item["now"]["value"]) == ("high", None)
    assert secret not in json.dumps(answer)

    def audited() -> int:
        ch_client.command("SYSTEM FLUSH ASYNC INSERT QUEUE")
        return int(
            ch_client.query(
                "SELECT count() FROM loom.audit_log WHERE org = {org:String}"
                " AND event_type = 'memory.sensitive_read'",
                parameters={"org": me["org"]},
            ).result_rows[0][0]
        )

    await asyncio.sleep(1.0)
    assert audited() == 0, "the run's answer returned no high value"
    by_key = await client.post(
        "/v1/memory.get",
        json={**_scope(me), "agent": AGENT, "memory_key": "card", "version": served["version"]},
    )
    assert by_key.status_code == 200 and by_key.json()["value"] == secret, by_key.text

    async def one() -> bool:
        return audited() == 1

    await eventually(one, description="the read by key is audited")


async def test_refused_value_is_withheld(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """The text a run read matches a deletion made since under another key: the
    revision is held and its text is withheld. The deleted key's own version is still
    returned, marked deleted."""
    secret = f"the vault code is tangerine-{uuid.uuid4().hex[:8]}"
    copy = await _set(client, me, "copy", secret)
    await _set(client, me, "copy", "replaced")
    original = await _set(client, me, "original", secret)
    run = await _run_with(client, me, ch_client, [("copy", copy, ""), ("original", original, "")])
    before = _by_key(await _content_of(client, me, run))
    assert before["copy"]["revisions"][0]["served"]["value"] == secret
    deleted = await client.post(
        "/v1/memory.delete", json={**_scope(me), "agent": AGENT, "memory_key": "original"}
    )
    assert deleted.status_code == 200 and deleted.json()["tombstoned"] is True, deleted.text

    items = _by_key(await _content_of(client, me, run))
    [held] = items["copy"]["revisions"]
    assert held["match"] == "version"
    assert (held["served"]["withheld"], held["served"]["value"]) == ("refused", None)
    assert secret not in json.dumps(items["copy"])
    own = items["original"]["revisions"][0]["served"]
    assert (own["value"], own["since"], own["withheld"]) == (secret, "deleted", "")


async def test_key_past_the_retention_window_is_not_served(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A key whose retention window has passed returns no text whatever the history
    still holds, and the coverage names the window."""
    _register(ch_client, me, retention_days=30, age_days=400)
    version = _put(ch_client, me, "old", "past its window", _now() - timedelta(days=60))
    answer = await _served_of(client, me, ch_client, [("old", version, "")])

    [item] = answer["items"]
    [revision] = item["revisions"]
    assert (revision["match"], revision["served"]) == ("none", None)
    assert item["now"]["found"] is False
    assert "past its window" not in json.dumps(answer)
    coverage = answer["coverage"]
    assert (coverage["complete"], coverage["retention_days"]) == (False, 30)
    gaps = [(g["kind"], g["reason"], g["count"]) for g in coverage["gaps"]]
    assert gaps == [("memory", "retention_window", 1)]


async def test_deleted_since_is_served_marked(
    client: httpx.AsyncClient,  # noqa: F811
    admin: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """The key a run read was deleted by its writer since: the text the run read is
    returned, marked deleted. The same for a key a user's erasure removed returns
    nothing."""
    now = _now()
    t1, t2 = now - timedelta(hours=4), now - timedelta(hours=2)
    user = f"alice-{uuid.uuid4().hex[:6]}"
    kept = _put(ch_client, me, "retired", "kept in history", t1)
    _put(ch_client, me, "retired", "kept in history", t2, created_at=t1, tombstoned_at=t2)
    theirs = _put(ch_client, me, "theirs", "alice's note", t1, user_id=user)
    _put(ch_client, me, "theirs", "alice's note", t2, created_at=t1, tombstoned_at=t2, user_id=user)
    run = await _run_with(client, me, ch_client, [("retired", kept, ""), ("theirs", theirs, "")])

    for key, text in (("retired", "kept in history"), ("theirs", "alice's note")):
        item = _by_key(await _content_of(client, me, run))[key]
        served = item["revisions"][0]["served"]
        assert (served["value"], served["since"]) == (text, "deleted")
        assert item["now"]["found"] is False

    erased = await admin.post(
        "/v1/erasure.request",
        json={"org": me["org"], "scope_type": "user_id", "scope_value": user, "requester": "o@l.t"},
    )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text
    answer = await _content_of(client, me, run)
    items = _by_key(answer)
    assert items["retired"]["revisions"][0]["served"]["value"] == "kept in history"
    [gone] = items["theirs"]["revisions"]
    assert (gone["match"], gone["served"]) == ("none", None)
    assert "alice's note" not in json.dumps(answer)


def _in_by_key(ch: Any, org: str, key: str) -> int:
    """How many version rows of `key` the parts of the history's `by_key` projection
    hold for the org: what a read by key finds, whatever the table's own order holds."""
    from server.core.ch_names import database

    return int(
        ch.query(
            f"SELECT count() FROM mergeTreeProjection({database()}, memory_versions, by_key)"
            " WHERE org = {org:String} AND memory_key = {key:String}",
            parameters={"org": org, "key": key},
        ).result_rows[0][0]
    )


async def test_no_revision_held_under_a_users_erasure_shows_no_row_of_today(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A receipt names a version the history does not hold, of a key that lies under no
    user and holds a version a consolidation wrote. While a user's erasure is
    unfinished a read by key hides such a key. Fails when the item then shows the row
    of today: the answer tells the key from one the namespace never held."""
    text = f"merged from two users' notes {uuid.uuid4().hex[:8]}"
    version = _put(
        ch_client, me, "merged", text, _now() - timedelta(hours=3), tags=["consolidated"]
    )
    run = await _run_with(
        client, me, ch_client, [("merged", version - 5, ""), ("never_held", 7, "")]
    )
    before = _by_key(await _content_of(client, me, run))
    assert before["merged"]["revisions"][0]["match"] == "none"
    assert (before["merged"]["now"]["found"], before["merged"]["now"]["version"]) == (
        True,
        str(version),
    )

    erasure_id = _ledger_row(ch_client, me, "user_id", "alice", "in_progress")
    try:
        during = _by_key(await _content_of(client, me, run))
    finally:
        _ledger_version(ch_client, me, erasure_id, "user_id", "alice", "completed", 2)
    assert during["merged"]["revisions"][0]["match"] == "none"
    assert during["merged"]["now"] == during["never_held"]["now"]
    assert during["merged"]["now"]["found"] is False
    assert text not in json.dumps(during)


async def test_a_fenced_shared_copy_answers_none_and_no_row_of_today(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A run was served the namespace's shared copy of a key one writer holds a lower
    version of. While an erasure that may reach the shared copies is unfinished the
    copy is not served. Fails when the answer then returns the writer's own text as
    the nearest version, the copy's text, or the copy of today."""
    copy = f"the shared runbook {uuid.uuid4().hex[:8]}"
    own = f"the writer's own draft {uuid.uuid4().hex[:8]}"
    _put(ch_client, me, "copied", own, _now() - timedelta(hours=5))
    shared = _share(ch_client, me, "copied", copy, _now() - timedelta(hours=3))
    run = await _run_with(client, me, ch_client, [("copied", shared, ""), ("never_held", 7, "")])
    before = _by_key(await _content_of(client, me, run))["copied"]
    assert before["revisions"][0]["match"] == "version"
    assert before["revisions"][0]["served"]["value"] == copy
    assert (before["now"]["found"], before["now"]["version"]) == (True, str(shared))

    erasure_id = _ledger_row(ch_client, me, "user_id", "alice", "in_progress")
    try:
        answer = await _content_of(client, me, run)
    finally:
        _ledger_version(ch_client, me, erasure_id, "user_id", "alice", "completed", 2)
    during = _by_key(answer)
    assert (
        during["copied"]["revisions"][0]["match"],
        during["copied"]["revisions"][0]["served"],
    ) == (
        "none",
        None,
    )
    assert during["copied"]["now"] == during["never_held"]["now"]
    assert copy not in json.dumps(answer) and own not in json.dumps(answer)


@pytest.mark.parametrize("purge", [False, True], ids=["tombstone", "purge"])
@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
async def test_served_text_erased_since_is_unavailable(
    client: httpx.AsyncClient,  # noqa: F811
    admin: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
    scope_type: str,
    purge: bool,
) -> None:
    """A key a run read is erased since, by an erasure of its user or of the namespace,
    in either mode. Fails when the answer holds its text, or any field or count that
    tells the erased revision from one the history never held. Fails too when the
    erasure leaves a row of the key in the `by_key` projection of the version history,
    which holds the key and its identity for every version."""
    text = f"must not return {uuid.uuid4().hex[:8]}"
    user = f"alice-{uuid.uuid4().hex[:6]}"
    version = _put(ch_client, me, "erased", text, _now() - timedelta(hours=3), user_id=user)
    receipts = [("erased", version, ""), ("never_held", version, "")]
    run = await _run_with(client, me, ch_client, receipts)
    before = _by_key(await _content_of(client, me, run))
    assert before["erased"]["revisions"][0]["served"]["value"] == text
    assert _in_by_key(ch_client, me["org"], "erased") == 1

    erased = await admin.post(
        "/v1/erasure.request",
        json={
            "org": me["org"],
            "scope_type": scope_type,
            "scope_value": user if scope_type == "user_id" else me["namespace"],
            "requester": "ops@loom.test",
            "purge": purge,
        },
    )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text

    assert _in_by_key(ch_client, me["org"], "erased") == 0
    answer = await _content_of(client, me, run)
    assert text not in json.dumps(answer)
    if scope_type == "namespace":
        # The run and its receipts went with the namespace: the id answers as one that
        # never existed.
        never = await _content_of(client, me, f"never-{uuid.uuid4().hex[:8]}")
        assert (answer["found"], answer["items"]) == (False, [])
        assert answer["coverage"]["gaps"] == never["coverage"]["gaps"]
        return
    items = _by_key(answer)
    assert items["erased"]["revisions"] == items["never_held"]["revisions"]
    assert items["erased"]["revisions"][0] == {
        "versions": [str(version)],
        "past_time": False,
        "match": "none",
        "served": None,
    }
    assert items["erased"]["now"] == items["never_held"]["now"]
    [gap] = [g for g in answer["coverage"]["gaps"] if g["kind"] == "memory"]
    assert (gap["reason"], gap["count"]) == ("not_recorded", 2)


async def test_a_head_an_erasure_stamped_answers_as_never_held(
    client: httpx.AsyncClient,  # noqa: F811
    me: dict[str, str],  # noqa: F811
    ch_client: Any,
) -> None:
    """A key erased in place after the run read it answers as a key the history never
    held: no text, and no field or count that tells the two apart."""
    version = _put(ch_client, me, "erased", "must not return", _now() - timedelta(hours=3))
    _stamp_head_deleted(ch_client, me, "erased")
    answer = await _served_of(
        client, me, ch_client, [("erased", version, ""), ("never_held", version, "")]
    )

    items = _by_key(answer)
    assert items["erased"]["revisions"] == items["never_held"]["revisions"]
    assert items["erased"]["revisions"][0]["match"] == "none"
    assert items["erased"]["revisions"][0]["served"] is None
    assert items["erased"]["now"] == items["never_held"]["now"]
    assert "must not return" not in json.dumps(answer)
    [gap] = [g for g in answer["coverage"]["gaps"] if g["kind"] == "memory"]
    assert (gap["reason"], gap["count"]) == ("not_recorded", 2)


# ---------------------------------------------------------------------- documents


async def test_document_passages_as_served(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A run was served a passage of a document that was ingested again since: the
    passage of the ingestion it read is returned, never one of the later ingestion, and
    nothing once an erasure of the document's writer stamped its chunks."""
    space = _Documents(control_plane_url)
    uri = f"doc://served/{uuid.uuid4().hex[:6]}"
    user = f"u-{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(org=space.org, namespaces=[space.ns], read_user_id=user)
    named = {"org": space.org, "namespace": space.ns}

    async def write(op: str, content: str, title: str) -> None:
        body = {**named, "source_uri": uri, "content": content, "title": title}
        await _sent(control_plane_url, op, body, f"ras-{uuid.uuid4().hex[:8]}", writer)

    await write("knowledge.add", GIRAFFES, "first")
    _receipts_kept(ch_client, space.org, space.ns)
    run = str((await space.call("run.begin", agent="w", goal="read a document"))["run_id"])
    request_id = f"ras-doc-{uuid.uuid4().hex[:8]}"
    found = await _sent(
        control_plane_url,
        "knowledge.search",
        {**named, "query": "teal giraffes north ridge"},
        request_id,
        run=run,
    )
    assert [hit["source_uri"] for hit in found["results"]] == [uri]
    await _landed_in(ch_client, space.ns, space.org, request_id=request_id)
    await _quiet_instant()
    await write("knowledge.upsert", HERONS, "second")

    async def listed() -> dict[str, Any]:
        got = await space.call("run.reliance", run_id=run, include_content=True)
        return got if got["items"] else {}

    answer = await eventually(listed, description="the document is listed")
    [item] = answer["items"]
    assert (item["kind"], item["key"]) == ("document", uri)
    [revision] = item["revisions"]
    served = revision["served"]
    assert (revision["match"], served["version"], served["since"]) == ("version", "1", "changed")
    assert served["value"] is None and served["whole_document"] is False
    assert served["passages"] and all("giraffes" in p["text"] for p in served["passages"])
    assert "herons" not in json.dumps(answer)
    assert (item["now"]["found"], item["now"]["version"]) == (True, "2")
    kinds = {k["kind"]: k["level"] for k in answer["coverage"]["kinds"]}
    assert kinds["documents"] == "identified"
    assert (answer["coverage"]["complete"], _gaps(answer)) == (True, set())

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180) as c:
        erased = await c.post(
            "/v1/erasure.request",
            json={**named, "scope_type": "user_id", "scope_value": user, "requester": "t@x.io"},
        )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text
    after = await space.call("run.reliance", run_id=run, include_content=True)
    assert "giraffes" not in json.dumps(after) and "herons" not in json.dumps(after)
    for item in after["items"]:
        assert [(r["match"], r["served"]) for r in item["revisions"]] == [("none", None)]
        assert item["now"]["found"] is False


async def test_a_cut_passage_list_keeps_the_newest_ingestion(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    """A run read more passages of a document's first ingestion than an answer keeps,
    then a passage of its second. The answer lists `cut` under documents and returns a
    passage of each ingestion. Fails when the cut keeps the first ingestion's passages
    alone, so the newest revision the run read answers `none` as one never stored."""
    from server.tasks.store.runs import DOCUMENT_PASSAGES

    space = _Documents(control_plane_url)
    uri = f"doc://served/{uuid.uuid4().hex[:6]}"
    writer = mint_test_token(
        org=space.org, namespaces=[space.ns], read_user_id=f"u-{uuid.uuid4().hex[:6]}"
    )
    named = {"org": space.org, "namespace": space.ns}

    async def write(op: str, content: str, title: str) -> None:
        body = {**named, "source_uri": uri, "content": content, "title": title}
        await _sent(control_plane_url, op, body, f"ras-{uuid.uuid4().hex[:8]}", writer)

    async def search(query: str) -> None:
        request_id = f"ras-doc-{uuid.uuid4().hex[:8]}"
        body = {**named, "query": query}
        found = await _sent(control_plane_url, "knowledge.search", body, request_id, run=run)
        assert [hit["source_uri"] for hit in found["results"]] == [uri]
        await _landed_in(ch_client, space.ns, space.org, request_id=request_id)

    await write("knowledge.add", GIRAFFES, "first")
    run = str((await space.call("run.begin", agent="w", goal="read a document"))["run_id"])
    await search("teal giraffes north ridge")
    columns = [*_COLUMNS, "doc_version"]
    [receipt] = ch_client.query(
        f"SELECT {', '.join(columns)} FROM loom.read_receipts WHERE org = {{org:String}}"
        " AND namespace = {ns:String} AND run_id = {run:String} AND kind = 'document'",
        parameters={"org": space.org, "ns": space.ns, "run": run},
    ).result_rows
    # As many more passages of the first ingestion as an answer keeps of a document.
    ch_client.insert(
        "loom.read_receipts",
        [[*receipt, 1000 + n] for n in range(DOCUMENT_PASSAGES)],
        column_names=[*columns, "chunk_idx"],
    )
    await _quiet_instant()
    await write("knowledge.upsert", HERONS, "second")
    await search("ochre herons weir")

    async def listed() -> dict[str, Any]:
        got = await space.call("run.reliance", run_id=run, include_content=True)
        return got if got["items"] and len(got["items"][0]["revisions"]) == 2 else {}

    answer = await eventually(listed, description="both revisions are listed")
    [item] = answer["items"]
    last, first = item["revisions"]
    assert [(r["match"], (r["served"] or {}).get("version")) for r in (last, first)] == [
        ("version", "2"),
        ("version", "1"),
    ]
    assert all("herons" in p["text"] for p in last["served"]["passages"])
    assert all("giraffes" in p["text"] for p in first["served"]["passages"])
    assert ("documents", "cut") in _gaps(answer)


# ------------------------------------------------------------------------- skills

_SKILL_COLUMNS = ["ts", "org", "namespace", "kind", "item_key", "version", "content_sha256"]


async def _skills_served(
    space: Space, ch: Any, receipts: list[tuple[str, int, str]], *, token: str
) -> dict[str, dict[str, Any]]:
    """The answer with content, by skill name, of a run opened in the space with
    `receipts` (skill name, revision number, content hash) under it, read as `token`."""
    _receipts_kept(ch, space.org, space.ns)
    run = str(space.ok("run.begin", space.token("sa:writer"), agent="w", goal="read")["run_id"])
    ch.insert(
        "loom.read_receipts",
        [
            [_now(), space.org, space.ns, "skill", name, revision, sha256, run]
            for name, revision, sha256 in receipts
        ],
        column_names=[*_SKILL_COLUMNS, "run_id"],
    )

    async def listed() -> dict[str, Any]:
        got = space.ok("run.reliance", token, run_id=run, include_content=True)
        return got if len(got["items"]) >= len({name for name, _, _ in receipts}) else {}

    answer = await eventually(listed, description=f"the skills of {run} are listed")
    assert {item["kind"] for item in answer["items"]} == {"skill"}
    return {**_by_key(answer), "": answer}


async def test_skill_as_served(control_plane_url: str, ch_client: Any) -> None:
    """A run read two revisions of a skill, one of another by its number alone, and one
    of a skill the namespace does not hold: each revision returns the body its rows
    hold, by the hash the read held or by its number, with what the skill serves now."""
    space = Space(control_plane_url, "ras-skills")
    writer = space.token("sa:writer")
    edited, steady = _Skill(space, ch_client), _Skill(space, ch_client)
    edited.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the old runbook.")
    edited.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    steady.published(1, _hours_ago(9), _hours_ago(8), "Rotate the keys each quarter.")
    missing = space.name("never-saved")
    items = await _skills_served(
        space,
        ch_client,
        [
            (edited.name, 1, edited.sha[1]),
            (edited.name, 2, edited.sha[2]),
            (steady.name, 1, ""),
            (missing, 1, ""),
        ],
        token=writer,
    )

    newest, first = items[edited.name]["revisions"]
    assert [(r["versions"], r["match"]) for r in (newest, first)] == [
        (["2"], "hash"),
        (["1"], "hash"),
    ]
    assert "new runbook" in newest["served"]["value"] and newest["served"]["since"] == "current"
    assert "old runbook" in first["served"]["value"] and first["served"]["since"] == "changed"
    today = items[edited.name]["now"]
    assert (today["found"], today["version"]) == (True, "2") and "new runbook" in today["value"]
    [by_number] = items[steady.name]["revisions"]
    assert by_number["match"] == "version" and "each quarter" in by_number["served"]["value"]
    # Today's text is given only beside a revision that is no longer the served one.
    assert items[steady.name]["now"]["value"] is None
    [none] = items[missing]["revisions"]
    assert (none["match"], none["served"]) == ("none", None)
    assert items[missing]["now"]["found"] is False
    coverage = items[""]["coverage"]
    assert {k["kind"]: k["level"] for k in coverage["kinds"]}["skills"] == "exact"
    assert [(g["kind"], g["reason"], g["count"]) for g in coverage["gaps"]] == [
        ("skills", "not_recorded", 1)
    ]


async def test_skill_revision_deleted_since_is_not_served(
    control_plane_url: str, ch_client: Any
) -> None:
    """The revision a run was served was deleted since. Fails when its body is returned,
    before or after its text rows are gone, or when a viewer receives the body of a
    revision of a skill archived since."""
    from tests.integration._skills import folder, manifest_sha

    space = Space(control_plane_url, "ras-skills")
    writer, viewer = space.token("sa:writer"), space.token("sa:viewer", "viewer")
    kept, removed, archived = (_Skill(space, ch_client) for _ in range(3))
    # The `save` row of the deleted revision is still stored, as it is until the
    # removal runs.
    kept.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the withdrawn runbook.")
    kept.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    kept.act("delete", 1, _hours_ago(2))
    # The removal has run: the rows of revision 1 are gone.
    removed.seq = 2
    removed.published(2, _hours_ago(5), _hours_ago(4), "Deploy with the new runbook.")
    removed.sha[1] = manifest_sha(folder(removed.name, "Deploy with the withdrawn runbook."))
    removed.act("delete", 1, _hours_ago(2))
    archived.published(1, _hours_ago(9), _hours_ago(8), "Deploy with the retired runbook.")
    archived.act("archive", 0, _hours_ago(3))
    receipts = [(s.name, 1, s.sha[1]) for s in (kept, removed, archived)]

    items = await _skills_served(space, ch_client, receipts, token=writer)
    for skill in (kept, removed):
        [revision] = items[skill.name]["revisions"]
        assert (revision["match"], revision["served"]) == ("none", None)
        assert (items[skill.name]["now"]["found"], items[skill.name]["now"]["version"]) == (
            True,
            "2",
        )
    assert "withdrawn runbook" not in json.dumps(items)
    # A writer reads the revision of a skill that serves nothing now, marked deleted.
    [retired] = items[archived.name]["revisions"]
    assert "retired runbook" in retired["served"]["value"]
    assert retired["served"]["since"] == "deleted"
    assert items[archived.name]["now"]["found"] is False

    seen = await _skills_served(space, ch_client, receipts, token=viewer)
    assert "retired runbook" not in json.dumps(seen)
    assert "withdrawn runbook" not in json.dumps(seen)
    for skill in (kept, removed, archived):
        assert [(r["match"], r["served"]) for r in seen[skill.name]["revisions"]] == [
            ("none", None)
        ]
