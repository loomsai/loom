"""A replaced value's restatements through the server: replacing a fact flags the live
row of another key that still states the replaced value, one-sided, and leaves a row
that never stated it untouched.

O states the deploy day; R restates O under another key; U is unrelated. R was flagged
against O when it was written and an allow settled the pair. O is then replaced by S,
which R does not restate, of O's type or of another: R is flagged `conflicted` against
the row that replaced O, after the replacement answers, the revised row is written by
nobody but its writer, U is never read as a restater, and a resolve of R decides R alone.
A replacement that changes O's type also flags a restater of the new type. Under the
Postgres authority, a restater an erasure removed there is never flagged.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.test_pg_authority import pg_authority as pg_authority  # noqa: E402
from tests.integration.test_pg_authority import pg_conn as pg_conn  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("restates")
O_KEY, O_VALUE = (
    "staging_deploy_day",
    ("Staging deploys run every Friday at 17:00 from the release branch"),
)
R_KEY, R_VALUE = (
    "deploy_schedule_note",
    ("Every Friday at 17:00 staging deploys run from the release branch"),
)
U_KEY, U_VALUE = "release_notes_owner", "Release notes are drafted by the docs team before each tag"
# A second restatement of O: like R, within THRESHOLD of O and not of S.
R2_KEY, R2_VALUE = (
    "staging_cadence",
    "At 17:00 every Friday, staging deploys run from the release branch",
)
S_VALUE = "Staging deploys now go out on Tuesday mornings, cut from main"
# Between the fake embedder's cosine of R to S (0.42) and of R to O (0.82): R conflicts
# with O and not with S. The precondition asserts fail loudly if the embedder moves.
THRESHOLD = 0.70
SEMANTIC = {"memory_type": "semantic"}


@pytest.fixture(autouse=True)
async def _ch_connected():
    from server.core.ch import get_client

    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


def _agent(control_plane_url: str, mint_test_token: Any, namespace: str) -> Any:
    from loom import Agent

    tok = mint_test_token(org=ORG, namespaces=[namespace], roles=["admin"])
    return Agent(org=ORG, namespace=namespace, agent="t", base_url=control_plane_url, api_key=tok)


async def _post(agent: Any, op: str, **body: Any) -> dict[str, Any]:
    payload = {"org": ORG, "namespace": agent.namespace, **body}
    return await agent.transport.post(f"/v1/{op}", payload)


async def _published(namespace: str) -> None:
    """Under the Postgres authority a write answers at its commit and its row reaches
    loom.memory at the next publication, even after a search already finds it: wait
    until the namespace owes loom.memory no delivery."""
    from server.core import pg

    if not pg.enabled():
        return
    import asyncpg

    from server.memory.store.pg_memory import MEMORY_ROW

    conn = await asyncpg.connect(os.environ["LOOM_PG_DSN"])
    try:

        async def none_owed() -> bool:
            return await conn.fetchval(
                "SELECT NOT EXISTS (SELECT 1 FROM loom.memory_deliveries WHERE org = $1"
                " AND namespace = $2 AND NOT settled AND targets & $3 <> 0)",
                ORG,
                namespace,
                MEMORY_ROW,
            )

        await eventually(none_owed, description=f"{namespace}'s rows in loom.memory")
    finally:
        await conn.close()


async def _stored(namespace: str, *ids: str) -> dict[str, dict[str, Any]]:
    """The head of each id as loom.memory holds it, once published: every persisted
    column, ids and hashes as strings, and whether it is tombstoned."""
    from server.core.ch import get_client

    await _published(namespace)
    rows = await get_client().query_all(
        "SELECT * EXCEPT (memory_id, content_sha256, conflict_with),"
        " toString(memory_id) AS memory_id, toString(content_sha256) AS content_sha256,"
        " arrayMap(x -> toString(x), conflict_with) AS conflict_with,"
        " tombstoned_at IS NOT NULL AS tombstoned"
        " FROM loom.memory FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}"
        " AND toString(memory_id) IN {ids:Array(String)}",
        params={"org": ORG, "ns": namespace, "ids": list(ids)},
    )
    return {str(r["memory_id"]): dict(r) for r in rows}


def _without(row: dict[str, Any], *columns: str) -> dict[str, Any]:
    return {c: v for c, v in row.items() if c not in columns}


async def _indexed(
    agent: Any, key: str, text: str, memory_type: str = "semantic", **identity: Any
) -> None:
    async def found() -> Any:
        hits = await agent.memory.search(text, memory_type=memory_type, top_k=5, **identity)
        return any(h.memory_key == key for h in hits)

    await eventually(found, description=f"{key}'s embedding is readable")


async def _conflicts(agent: Any) -> dict[str, dict[str, Any]]:
    out = await _post(agent, "conflicts.list", limit=50)
    return {str(r["memory_id"]): r for r in out["rows"]}


async def _restate_rows(agent: Any) -> list[dict[str, Any]]:
    out = await _post(agent, "audit.list", event_type="memory.restates_flagged", limit=50)
    rows = []
    for r in out["rows"]:
        subject = r["subject"]
        rows.append(json.loads(subject) if isinstance(subject, str) else subject)
    return rows


async def _marked(agent: Any) -> list[dict[str, Any]]:
    """The restate audit rows, once there is one: the mark runs after the replacement
    answers, and its audit row is the last thing it writes."""
    return await eventually(lambda: _restate_rows(agent), description="the restate mark")


async def _write(agent: Any, key: str, value: str, *, session: str | None) -> str:
    """`value` under `key`; memory.bulk_set for a session's writes, as a capture does."""
    if session is None:
        return str((await agent.memory.set(key, value, **SEMANTIC))["memory_id"])
    out = await agent.memory.bulk_set(
        [{"memory_key": key, "value": value, **SEMANTIC}], session_id=session
    )
    (row,) = out["written"]
    return str(row["memory_id"])


async def _replace(agent: Any, path: str, o_id: str) -> str:
    """Replace O's value with S by `path`; the id of the row that holds S."""
    if path == "update_by_id":
        assert (await agent.memory.update_by_id(o_id, S_VALUE))["updated"] is True
        return o_id
    if path in ("set", "set_retyped"):
        # A retype leaves R, of O's type, the restater to flag.
        typed = {"memory_type": "preference"} if path == "set_retyped" else SEMANTIC
        return str((await agent.memory.set(O_KEY, S_VALUE, **typed))["memory_id"])
    session = "s2" if path == "bulk_set_other_session" else None
    out = await agent.memory.bulk_set(
        [{"memory_key": O_KEY, "value": S_VALUE, **SEMANTIC}], session_id=session
    )
    (row,) = out["written"]
    return str(row["memory_id"])


async def _settled_restater(agent: Any, ns: str, *, session: str | None) -> tuple[str, str, str]:
    """O, then R flagged against O and settled with `allow`, then U: their ids."""
    o_id = await _write(agent, O_KEY, O_VALUE, session=session)
    await _indexed(agent, O_KEY, O_VALUE, **({"session_id": session} if session else {}))
    r_id = await _write(agent, R_KEY, R_VALUE, session=session)
    flagged = await _stored(ns, o_id, r_id)
    assert flagged[r_id]["status"] == "conflicted", "precondition: R conflicts with O"
    assert o_id in flagged[r_id]["conflict_with"]
    out = await agent.conflicts.resolve(r_id, "allow", reason="both hold")
    assert out["resolved"] is True
    u_id = await _write(agent, U_KEY, U_VALUE, session=session)
    await _indexed(agent, U_KEY, U_VALUE, **({"session_id": session} if session else {}))
    settled = await _stored(ns, o_id, r_id, u_id)
    assert {settled[i]["status"] for i in (o_id, r_id, u_id)} == {"active"}
    return o_id, r_id, u_id


@pytest.mark.parametrize(
    "path", ["update_by_id", "set", "set_retyped", "bulk_set", "bulk_set_other_session"]
)
async def test_a_replaced_value_flags_its_restater_and_not_an_unrelated_row(
    control_plane_url: str, mint_test_token: Any, path: str
) -> None:
    ns = f"restates-{uuid.uuid4().hex[:6]}"
    other_session = path == "bulk_set_other_session"
    session = "s1" if other_session else None
    async with _agent(control_plane_url, mint_test_token, ns) as a:
        await a.namespaces.register(
            owner_email="itest@loom",
            conflict_threshold=THRESHOLD,
            default_conflict_policy="newest_wins" if other_session else None,
        )
        o_id, r_id, u_id = await _settled_restater(a, ns, session=session)
        before = await _stored(ns, o_id, r_id, u_id)
        s_id = await _replace(a, path, o_id)
        assert (s_id == o_id) is not other_session
        (audit,) = await _marked(a)

        after = await _stored(ns, o_id, r_id, u_id, s_id)
        restater = after[r_id]
        assert restater["status"] == "conflicted" and s_id in restater["conflict_with"]
        assert restater["version"] > before[r_id]["version"]
        # The flag's own columns aside, the restater is its pre-revision read.
        flag = ("status", "conflict_with", "version")
        assert _without(restater, *flag) == _without(before[r_id], *flag)
        assert after[u_id] == before[u_id], "a row that never stated O is not written"
        # The row that holds S is written by its writer alone: no peer named.
        assert (after[s_id]["status"], after[s_id]["conflict_with"]) == ("active", [])
        if other_session:
            assert (after[o_id]["status"], after[o_id]["superseded_by"]) == ("superseded", s_id)
            assert set(restater["conflict_with"]) >= {o_id, s_id}

        listed = await _conflicts(a)
        assert list(listed) == [r_id]
        assert (audit["memory_id"], audit["retired_sha256"]) == (
            s_id,
            before[o_id]["content_sha256"],
        )
        (item,) = audit["flagged"]
        assert (item["memory_id"], item["was_conflicted"]) == (r_id, False)
        assert item["version"] == listed[r_id]["version"] == restater["version"]
        assert item["value_sha256"] == listed[r_id]["content_sha256"]
        # What the Review queue compares to tell a later flag or unlink from this one.
        assert item["conflict_with"] == listed[r_id]["conflict_with"] == restater["conflict_with"]
        assert R_VALUE not in json.dumps(audit) and S_VALUE not in json.dumps(audit)

        if not other_session:
            return
        # Allowed as the queue sends it: R alone is written, and the pair is bound to the
        # live texts, never by key to O's replaced one.
        out = await a.conflicts.resolve(r_id, "allow", reason="both hold")
        assert out["resolved"] is True and out["affected_memory_ids"] == [r_id]
        settled = await _stored(ns, o_id, r_id, s_id)
        assert [settled[i]["status"] for i in (r_id, o_id, s_id)] == [
            "active",
            "superseded",
            "active",
        ]
        assert settled[s_id]["conflict_with"] == after[s_id]["conflict_with"]
        (pair,) = await a.conflicts.allowlist_list()
        assert {pair["memory_key_a"], pair["memory_key_b"]} == {R_KEY, O_KEY}
        assert pair["bound"] is True


async def test_a_retype_flags_a_restater_of_the_new_type(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """P restates O as a `preference`, so neither write compared it with O. A memory.set
    that replaces O's value and changes its type to `preference` reads the rows of both
    types and flags P against the row that holds S."""
    ns = f"restates-{uuid.uuid4().hex[:6]}"
    async with _agent(control_plane_url, mint_test_token, ns) as a:
        await a.namespaces.register(owner_email="itest@loom", conflict_threshold=THRESHOLD)
        o_id = await _write(a, O_KEY, O_VALUE, session=None)
        await _indexed(a, O_KEY, O_VALUE)
        p_id = str((await a.memory.set(R_KEY, R_VALUE, memory_type="preference"))["memory_id"])
        await _indexed(a, R_KEY, R_VALUE, memory_type="preference")
        before = await _stored(ns, o_id, p_id)
        assert before[p_id]["status"] == "active", "precondition: P is not compared with O"
        s_id = await _replace(a, "set_retyped", o_id)
        (audit,) = await _marked(a)
        after = await _stored(ns, p_id, s_id)
        assert (after[p_id]["status"], after[p_id]["conflict_with"]) == ("conflicted", [s_id])
        assert (after[s_id]["status"], after[s_id]["memory_type"]) == ("active", "preference")
        assert [i["memory_id"] for i in audit["flagged"]] == [p_id]


async def test_contract_on_a_restater_removes_only_it(
    control_plane_url: str, mint_test_token: Any
) -> None:
    ns = f"restates-{uuid.uuid4().hex[:6]}"
    async with _agent(control_plane_url, mint_test_token, ns) as a:
        await a.namespaces.register(owner_email="itest@loom", conflict_threshold=THRESHOLD)
        o_id, r_id, u_id = await _settled_restater(a, ns, session=None)
        await _replace(a, "update_by_id", o_id)
        await _marked(a)
        out = await a.conflicts.resolve(r_id, "contract", reason="restates the old day")
        assert out["resolved"] is True and out["affected_memory_ids"] == [r_id]
        rows = await _stored(ns, o_id, r_id, u_id)
        assert rows[r_id]["tombstoned"]
        assert [rows[i]["status"] for i in (o_id, u_id)] == ["active", "active"]
        assert not rows[o_id]["tombstoned"] and not rows[u_id]["tombstoned"]


async def test_a_restater_the_postgres_authority_erased_is_not_flagged(
    control_plane_url: str, mint_test_token: Any, pg_conn: Any
) -> None:
    """ClickHouse still holds an erased row until the erasure's ClickHouse steps run; the
    evidence row inserted here is that window. The probe leaves the erased R out, so its
    mark flags R2, which restates O too, and leaves R as it was. Kept in, R would have the
    authority refuse the whole mark after the response (a `restates.mark` drop), and R2
    would stay unflagged."""
    ns = f"restates-{uuid.uuid4().hex[:6]}"
    async with _agent(control_plane_url, mint_test_token, ns) as a:
        await a.namespaces.register(owner_email="itest@loom", conflict_threshold=THRESHOLD)
        o_id, r_id, _ = await _settled_restater(a, ns, session=None)
        r2_id = await _write(a, R2_KEY, R2_VALUE, session=None)
        assert (await a.conflicts.resolve(r2_id, "allow", reason="both hold"))["resolved"]
        await _indexed(a, R2_KEY, R2_VALUE)
        before = await _stored(ns, r_id, r2_id)
        assert {before[i]["status"] for i in (r_id, r2_id)} == {"active"}
        await pg_conn.execute(
            "INSERT INTO loom.erased_memories (org, namespace, memory_id) VALUES ($1, $2, $3)",
            ORG,
            ns,
            uuid.UUID(r_id),
        )
        out = await _post(a, "memory.update_by_id", memory_id=o_id, value=S_VALUE)
        assert out["updated"] is True and not out.get("degraded")
        (audit,) = await _marked(a)
        assert [i["memory_id"] for i in audit["flagged"]] == [r2_id]
        assert await _stored(ns, r_id) == {r_id: before[r_id]}
        assert list(await _conflicts(a)) == [r2_id]


async def test_conflicts_count_and_health_include_the_restater(
    control_plane_url: str, mint_test_token: Any
) -> None:
    ns = f"restates-{uuid.uuid4().hex[:6]}"
    async with _agent(control_plane_url, mint_test_token, ns) as a:
        await a.namespaces.register(owner_email="itest@loom", conflict_threshold=THRESHOLD)
        o_id, _, _ = await _settled_restater(a, ns, session=None)
        # Read before the replacement, so a stale cached count would show.
        assert (await _post(a, "conflicts.list", count_only=True))["total"] == 0
        assert (await _post(a, "memory.health", events_only=True))["conflicted"] == 0
        await _replace(a, "update_by_id", o_id)
        await _marked(a)
        assert (await _post(a, "conflicts.list", count_only=True))["total"] == 1
        assert (await _post(a, "memory.health", events_only=True))["conflicted"] == 1
