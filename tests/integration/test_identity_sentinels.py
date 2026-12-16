"""The identity sentinel `Agent.call` stamps when a call names no run, user or
session ("-") reads as unset: memory.search with `run_id: "-"` reads every run's
rows, memory.update with `user_id` / `session_id` "-" (or `agent: "*"`) resolves
the key across the namespace, a startup context.pack reads every user's rows, and
run.begin mints an id of its own. A named value still narrows, except a context.pack's
session: it names the session that reads, and narrows the pack's memories only under
`read_scope: own_session`. An empty `user_id` addresses "-", not a row stored under
the empty string. A `procedure.revise` or `procedure.evolve` that names no session
writes the procedure it read, under the agent and session that hold it."""

from __future__ import annotations

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402
from tests.integration.past_time_scenarios._harness import insert_version  # noqa: E402

ORG = unique_org("id-sentinel")
# What an operator runs to list the rows stored under an empty user or session, narrowed
# to one namespace.
_LIVE_UNDER_EMPTY = (
    "SELECT memory_key FROM loom.memory FINAL WHERE tombstoned_at IS NULL"
    " AND (user_id = '' OR session_id = '') AND org = {org:String}"
    " AND namespace = {ns:String} ORDER BY memory_key"
)
_EMPTY = {"user_id": "", "session_id": ""}
_PROCEDURE = {
    "name": "Roll back a deploy",
    "situation": "A deploy went wrong and must be rolled back.",
    "steps": ["Find the last good release.", "Deploy it."],
}
# The procedure's steps and one more, as the graph a revision proposes.
_LONGER = [*_PROCEDURE["steps"], "Check the health page."]
_REVISED = {
    "nodes": [{"id": f"n{i}", "text": text} for i, text in enumerate(_LONGER, 1)],
    "edges": [{"src": f"n{i}", "dst": f"n{i + 1}"} for i in range(1, len(_LONGER))],
}
# The live rows of one key: the tuple each is stored under, its version and the
# revision its procedure serves.
_LIVE_AT_KEY = (
    "SELECT agent, user_id, session_id, version, JSONExtractInt(value, 'revision')"
    " FROM loom.memory FINAL WHERE tombstoned_at IS NULL AND org = {org:String}"
    " AND namespace = {ns:String} AND memory_key = {key:String}"
    " ORDER BY agent, user_id, session_id"
)


async def _post(c: httpx.AsyncClient, op: str, /, **body: Any) -> dict[str, Any]:
    """The op's answer to `body` as written: `Agent.call` stamps "-" where a call names
    no user or session, so an empty one is posted without it."""
    r = await c.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, r.text
    return r.json()


def _client(base_url: str, token: str) -> httpx.AsyncClient:
    headers = {"Authorization": f"Bearer {token}"}
    return httpx.AsyncClient(base_url=base_url, headers=headers, timeout=30)


@pytest.mark.asyncio
async def test_search_with_the_run_sentinel_reads_rows_written_inside_a_run(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    ns = f"rs-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        run_id = (await a.run.begin(goal="Pick the deploy window"))["run_id"]
        await a.memory.set(
            "deploy:window",
            "Deploys go out on Tuesday mornings.",
            memory_type="semantic",
            run_id=run_id,
        )
        await a.memory.set(
            "deploy:freeze", "Deploys pause during the Tuesday freeze.", memory_type="semantic"
        )

    # Another agent reads every author's rows, so the writer's read-your-writes pass
    # cannot add the rows back.
    body = {"agent": "*", "query": "Tuesday deploys", "top_k": 10, "auto_touch": False}
    async with Agent(
        org=ORG, namespace=ns, agent="r", base_url=control_plane_url, api_key=tok
    ) as a:

        async def keys(want: set[str], **scope: str) -> set[str]:
            out = await a.call("memory.search", body, **scope)
            found = {h["memory_key"] for h in out["results"]}
            return found if found == want else set()

        # Embeddings land a moment after the write, so each read is polled.
        await eventually(
            lambda: keys({"deploy:window"}, run_id=run_id),
            description="a named run_id reads only that run's row",
        )
        await eventually(
            lambda: keys({"deploy:window", "deploy:freeze"}),
            description='the stamped run_id "-" reads every run\'s rows',
        )


@pytest.mark.asyncio
async def test_update_with_the_identity_sentinels_resolves_the_key_across_identities(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    ns = f"us-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "deploy:day",
            "Deploys go out on Tuesday.",
            memory_type="semantic",
            user_id="u1",
            session_id="s1",
        )
        # The writer's own call stamps user_id and session_id "-".
        own = await a.call("memory.update", {"memory_key": "deploy:day", "value": "Wednesday."})

    async with Agent(
        org=ORG, namespace=ns, agent="r", base_url=control_plane_url, api_key=tok
    ) as a:
        other = await a.call(
            "memory.update", {"agent": "*", "memory_key": "deploy:day", "value": "Thursday."}
        )

    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        got = await a.memory.get("deploy:day", user_id="u1", session_id="s1")

    assert (own["updated"], own["reason"]) == (True, "")
    assert other["updated"] is True and other["new_version"] > own["new_version"]
    assert got is not None and got["value"] == "Thursday."
    # Both updates landed on the writer's row (read back under its own user and session)
    # and kept its author.
    assert own["memory_id"] == other["memory_id"] == got["memory_id"]
    assert got["agent"] == "w" and got["version"] == other["new_version"]


@pytest.mark.asyncio
async def test_a_row_stored_under_an_empty_user_is_not_the_one_an_empty_user_addresses(
    control_plane_url: str, mint_test_token, ch_client: Any
) -> None:
    """`memory.set` stores no empty `user_id` or `session_id`, so the two rows are inserted
    straight into the store. A get, a list and a delete that send `user_id: ""` address
    "-": each answers as for a missing row and the row stays live, where the op
    addressed by id reads it. Under an empty session alone a get still reads the row:
    it looks the key up under any session of the same user."""
    ns = f"es-{uuid.uuid4().hex[:6]}"
    who = {"org": ORG, "namespace": ns, "agent": "w"}
    fact, hour = "Deploys go out on Tuesday.", "Deploys start at nine."
    row_id = str(uuid.uuid4())
    at = datetime.now(UTC) - timedelta(minutes=5)
    insert_version(ch_client, who, "deploy:day", fact, at, user_id="", memory_id=row_id)
    insert_version(ch_client, who, "deploy:hour", hour, at, session_id="")
    async with _client(control_plane_url, mint_test_token(org=ORG)) as c:
        op = partial(_post, c)
        got = await op("memory.get", **who, memory_key="deploy:day", user_id="")
        listed = await op("memory.list", **who, user_id="")
        deleted = await op("memory.delete", **who, memory_key="deploy:day", user_id="")
        by_id = await op("memory.get_by_id", org=ORG, memory_id=row_id)
        by_session = await op("memory.get", **who, memory_key="deploy:hour", session_id="")

    assert got["found"] is False, got
    assert listed["entries"] == [], listed
    assert (deleted["tombstoned"], deleted["found"]) == (False, False), deleted
    live = ch_client.query(_LIVE_UNDER_EMPTY, parameters={"org": ORG, "ns": ns}).result_rows
    assert [key for (key,) in live] == ["deploy:day", "deploy:hour"]
    assert (by_id["found"], by_id["value"], by_id["user_id"]) == (True, fact, ""), by_id
    assert (by_session["found"], by_session["value"]) == (True, hour), by_session
    assert by_session["session_id"] == "", by_session


@pytest.mark.asyncio
async def test_a_delete_and_an_unpin_reach_a_row_stored_under_an_empty_session(
    control_plane_url: str, mint_test_token, ch_client: Any
) -> None:
    """Under an empty session alone a delete and an unpin still reach the row: each looks
    the key up under any agent and session of the same user. The unpinned row stays under
    the empty session, and the deleted one leaves the operator's list."""
    ns = f"ed-{uuid.uuid4().hex[:6]}"
    who = {"org": ORG, "namespace": ns, "agent": "w"}
    fact, hour = "Deploys go out on Tuesday.", "Deploys start at nine."
    pinned_id = str(uuid.uuid4())
    at = datetime.now(UTC) - timedelta(minutes=5)
    insert_version(ch_client, who, "deploy:day", fact, at, session_id="")
    insert_version(
        ch_client, who, "deploy:hour", hour, at, session_id="", pinned=1, memory_id=pinned_id
    )
    # An unpin takes an admin.
    async with _client(control_plane_url, mint_test_token(org=ORG, roles=["admin"])) as c:
        op = partial(_post, c)
        unpinned = await op("memory.unpin", **who, memory_key="deploy:hour", session_id="")
        deleted = await op("memory.delete", **who, memory_key="deploy:day", session_id="")
        gone = await op("memory.get", **who, memory_key="deploy:day", session_id="")
        after = await op("memory.get_by_id", org=ORG, memory_id=pinned_id)

    assert (unpinned["unpinned"], unpinned["memory_id"]) == (True, pinned_id), unpinned
    assert (deleted["tombstoned"], deleted["found"]) == (True, True), deleted
    assert gone["found"] is False, gone
    live = ch_client.query(_LIVE_UNDER_EMPTY, parameters={"org": ORG, "ns": ns}).result_rows
    assert [key for (key,) in live] == ["deploy:hour"]
    assert (after["found"], after["value"], after["pinned"]) == (True, hour, False), after
    assert (after["session_id"], after["version"]) == ("", unpinned["version"]), after


@pytest.mark.asyncio
async def test_a_procedure_added_with_an_empty_user_is_listed_with_one(
    control_plane_url: str, mint_test_token
) -> None:
    """`procedure.add` stores its row under "-" for an empty user and session, and a list
    that sends the same reads the row there: it serves the stored name and situation."""
    ns = f"pl-{uuid.uuid4().hex[:6]}"
    who = {"org": ORG, "namespace": ns, "agent": "w"}
    async with _client(control_plane_url, mint_test_token(org=ORG)) as c:
        added = await _post(c, "procedure.add", **who, **_EMPTY, **_PROCEDURE)
        stored = await _post(c, "memory.get_by_id", org=ORG, memory_id=added["memory_id"])
        listed = await _post(c, "procedure.list", **who, **_EMPTY)

    assert (stored["found"], stored["user_id"], stored["session_id"]) == (True, "-", "-"), stored
    assert [(p["memory_key"], p["name"], p["situation"]) for p in listed["procedures"]] == [
        (added["memory_key"], _PROCEDURE["name"], _PROCEDURE["situation"])
    ], listed


@pytest.mark.asyncio
async def test_a_procedure_added_with_an_empty_user_is_matched_with_one(
    control_plane_url: str, mint_test_token, require_real_embedder
) -> None:
    """A match that sends an empty user and session reads the body of the procedure it
    found under "-", where `procedure.add` stored it, and serves it."""
    ns = f"pm-{uuid.uuid4().hex[:6]}"
    who = {"org": ORG, "namespace": ns, "agent": "w"}
    async with _client(control_plane_url, mint_test_token(org=ORG)) as c:
        added = await _post(c, "procedure.add", **who, **_EMPTY, **_PROCEDURE)

        async def matched() -> list[dict[str, Any]]:
            situation = "The deploy broke production and has to be rolled back."
            out = await _post(c, "procedure.match", **who, **_EMPTY, situation=situation)
            return out["matches"]

        # The embedding lands a moment after the write, so the match is polled.
        matches = await eventually(matched, description="the match finds the procedure")

    assert [(m["memory_key"], m["name"]) for m in matches] == [
        (added["memory_key"], _PROCEDURE["name"])
    ], matches


@pytest.mark.asyncio
async def test_a_revise_and_an_evolve_that_name_no_session_write_the_procedure_they_read(
    control_plane_url: str, mint_test_token, ch_client: Any
) -> None:
    """Fails when a revision or an evolve by another agent that names no session answers
    500, or stores a second row under "-": each reads the procedure `procedure.add`
    stored under a named session, as `memory.get` finds it, and writes that row."""
    ns = f"pr-{uuid.uuid4().hex[:6]}"
    held = {"org": ORG, "namespace": ns, "agent": "w"}
    asked = {**held, "agent": "r"}
    async with _client(control_plane_url, mint_test_token(org=ORG)) as c:
        op = partial(_post, c)
        added = await op("procedure.add", **held, session_id="s1", **_PROCEDURE)
        key = {"memory_key": added["memory_key"]}
        revised = await op("procedure.revise", **asked, **key, graph=_REVISED)
        evolved = await op("procedure.evolve", **asked, **key)

    assert (revised["revision"], revised["steps"]) == (2, _LONGER), revised
    assert revised["version"] > added["version"], (added, revised)
    assert (evolved["revision"], evolved["version"] > revised["version"]) == (2, True), evolved
    at_key = {"org": ORG, "ns": ns, "key": added["memory_key"]}
    live = ch_client.query(_LIVE_AT_KEY, parameters=at_key).result_rows
    assert live == [("w", "-", "s1", evolved["version"], 2)]


@pytest.mark.asyncio
async def test_a_revise_and_an_evolve_write_a_procedure_stored_under_an_empty_session(
    control_plane_url: str, mint_test_token, ch_client: Any
) -> None:
    """Fails when a revision or an evolve of a procedure stored under an empty session
    answers 500, or stores a second row under "-". `procedure.add` stores no empty
    session, so the row is a copy of one it stored, inserted straight into the store."""
    ns, seed = f"pe-{uuid.uuid4().hex[:6]}", f"ps-{uuid.uuid4().hex[:6]}"
    held = {"org": ORG, "namespace": ns, "agent": "w"}
    at = datetime.now(UTC) - timedelta(minutes=5)
    async with _client(control_plane_url, mint_test_token(org=ORG)) as c:
        op = partial(_post, c)
        added = await op("procedure.add", **{**held, "namespace": seed}, **_PROCEDURE)
        key = {"memory_key": added["memory_key"]}
        body = await op("memory.get", **{**held, "namespace": seed}, **key)
        stored = insert_version(
            ch_client,
            held,
            key["memory_key"],
            json.dumps(body["value"]),
            at,
            session_id="",
            memory_type="procedural",
        )
        revised = await op("procedure.revise", **held, **key, session_id="", graph=_REVISED)
        evolved = await op("procedure.evolve", **held, **key)

    assert (revised["revision"], revised["version"] > stored) == (2, True), revised
    assert (evolved["revision"], evolved["version"] > revised["version"]) == (2, True), evolved
    at_key = {"org": ORG, "ns": ns, "key": added["memory_key"]}
    live = ch_client.query(_LIVE_AT_KEY, parameters=at_key).result_rows
    assert live == [("w", "-", "", evolved["version"], 2)]


@pytest.mark.asyncio
async def test_an_observation_recorded_with_an_empty_user_is_read_with_one(
    control_plane_url: str, mint_test_token
) -> None:
    """`observe.record` stores its row under "-" for an empty user and session, where a
    `memory.get` that sends the same reads it."""
    ns = f"ob-{uuid.uuid4().hex[:6]}"
    who = {"org": ORG, "namespace": ns, "agent": "w"}
    call = {"tool_name": "Bash", "tool_input": {"command": "ls"}, "tool_output": "ok"}
    async with _client(control_plane_url, mint_test_token(org=ORG)) as c:
        recorded = await _post(c, "observe.record", **who, **_EMPTY, **call)
        got = await _post(c, "memory.get", **who, **_EMPTY, memory_key=recorded["memory_key"])

    assert recorded["memory_key"] == f"obs:-:{recorded['content_sha256'][:8]}", recorded
    assert (got["found"], got["user_id"], got["session_id"]) == (True, "-", "-"), got
    assert (got["agent"], got["memory_type"], got["source_trace"]) == (
        "w",
        "episodic",
        "observe.record",
    ), got
    assert (got["content_sha256"], got["tags"]) == (
        recorded["content_sha256"],
        recorded["tags"],
    ), got
    assert got["value"] == {
        "file_paths": [],
        "kind": "command_run",
        "narrative": '[command_run] tool=Bash\ninput: {"command":"ls"}\noutput: ok',
        "tool_name": "Bash",
    }, got


@pytest.mark.asyncio
async def test_startup_pack_with_the_identity_sentinels_reads_every_users_rows(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    ns = f"sp-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "deploy:day",
            "Deploys go out on Tuesday.",
            memory_type="semantic",
            user_id="u1",
            session_id="s1",
        )

        # `Agent.call` stamps user_id and session_id "-".
        async def memories() -> str:
            pack = await a.call("context.pack", {"mode": "startup", "query": "", "top_k": 5})
            text = pack["sections"].get("memories", "")
            return text if "Deploys go out on Tuesday." in text else ""

        await eventually(memories, description="the startup pack recalls another user's row")


@pytest.mark.asyncio
@pytest.mark.parametrize("pack_session", ["s0", "-"])
async def test_startup_pack_skips_transcripts_before_its_limit(
    control_plane_url: str, mint_test_token, pack_session: str
) -> None:
    """A session's tool-call transcripts (and, across sessions, a reflection) are newer than
    its durable fact; the startup pack still serves the fact, whether it names the session
    or stamps "-" for every session."""
    from loom import Agent

    ns = f"sw-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "deploy:day", "Deploys go out on Tuesday.", memory_type="semantic", session_id="s0"
        )
        for i in range(12):
            await a.call(
                "observe.record",
                {"tool_name": "Bash", "tool_input": {"command": f"ls {i}"}, "tool_output": "ok"},
                session_id="s0",
            )
        await a.memory.set(
            "reflection:r1", "Retries hid the drift.", memory_type="reflection", session_id="s1"
        )

        async def memories() -> str:
            pack = await a.call(
                "context.pack",
                {"mode": "startup", "query": "", "top_k": 3},
                session_id=pack_session,
            )
            text = pack["sections"].get("memories", "")
            return text if "Deploys go out on Tuesday." in text else ""

        text = await eventually(memories, description="the fact outlives newer transcripts")

    assert "ls " not in text and "Retries hid the drift." not in text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"query": "When do deploys go out?", "only_sections": ["memories", "decisions"]},
        {"mode": "startup", "query": ""},
    ],
    ids=["by query", "at startup"],
)
async def test_a_pack_naming_a_new_session_recalls_an_earlier_sessions_memory(
    control_plane_url: str, mint_test_token, body: dict[str, Any]
) -> None:
    """A pack's `session_id` names the session that reads (a coding plugin sends its own
    at every prompt): a fact an earlier session wrote comes back, and
    `read_scope: own_session` keeps the pack to the session it names."""
    from loom import Agent

    ns = f"ps-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    fact = "Deploys go out on Tuesday."
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        await a.memory.set(
            "deploy:day", fact, memory_type="semantic", user_id="u1", session_id="s-earlier"
        )

        async def memories(session_id: str, **fields: str) -> str:
            pack = await a.call(
                "context.pack",
                {**body, "top_k": 3, **fields},
                user_id="u1",
                session_id=session_id,
            )
            return pack["sections"].get("memories", "")

        async def recalled() -> bool:
            return fact in await memories("s-new")

        await eventually(recalled, description="a new session's pack recalls the fact")
        assert fact in await memories("s-earlier", read_scope="own_session")
        assert fact not in await memories("s-new", read_scope="own_session")
        # Another user's pack, bounded to that user, reads none of it from any session.
        other = await a.call("context.pack", {**body, "top_k": 3}, user_id="u2", session_id="s-new")
        assert fact not in other["sections"].get("memories", "")


@pytest.mark.asyncio
async def test_run_begin_with_the_run_sentinel_opens_a_run_of_its_own(
    control_plane_url: str, mint_test_token
) -> None:
    from loom import Agent

    ns = f"rb-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=ORG)
    async with Agent(
        org=ORG, namespace=ns, agent="w", base_url=control_plane_url, api_key=tok
    ) as a:
        # `Agent.call` stamps run_id "-": each begin gets a server-made id.
        first = await a.call("run.begin", {"goal": "Pick the deploy window"})
        second = await a.call("run.begin", {"goal": "Pick the deploy day"})
        got = await a.call("run.get", {"run_id": first["run_id"]})

    assert "-" not in (first["run_id"], second["run_id"])
    assert first["run_id"] != second["run_id"]
    assert got["run"]["goal"] == "Pick the deploy window"
