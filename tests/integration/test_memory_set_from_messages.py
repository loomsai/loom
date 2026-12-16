"""End-to-end test of memory.set_from_messages — the LLM-extraction path.

Runs against a live Loom + CH like the other integration tests. The
test exercises whatever LLM provider the server is configured for —
fake-extract in CI without OPENAI_API_KEY, real openai in deployments
that set it. Both produce a parseable JSON response and at least one
extracted fact.
"""

from __future__ import annotations

import json
import os
import sys
import uuid
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually, overrides_adopted_sync  # noqa: E402
from tests.integration._resources import minted_identity  # noqa: E402

# No flaky marker (fake-provider mode): set_from_messages writes to loom.memory
# synchronously and the fake extractor is deterministic; the memory.list read-back
# below is polled via eventually() to bridge any FINAL-visibility lag under load.
# NOTE: with a REAL LLM provider (OPENAI_API_KEY set) the exact extracted keys
# become provider-dependent — restore reruns for that mode if you run it in CI.


def _post(url: str, path: str, body: dict, token: str) -> httpx.Response:
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    with httpx.Client(base_url=url, timeout=20.0) as c:
        return c.post(path, json=body, headers=headers)


@pytest.mark.asyncio
async def test_set_from_messages_writes_extracted_facts(
    control_plane_url,
    mint_test_token,
) -> None:
    """A messages payload runs through the fake extractor and lands as
    one or more memory rows. memory.list then surfaces them by key."""
    suffix = uuid.uuid4().hex[:6]
    me = minted_identity(mint_test_token, f"sfm-{suffix}")

    r = _post(
        control_plane_url,
        "/v1/memory.set_from_messages",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": "a",
            "user_id": "-",
            "messages": [
                {"role": "user", "content": "My dog Bowie is seven years old."},
                {"role": "assistant", "content": "Noted that Bowie is seven."},
                {
                    "role": "user",
                    "content": "Also we deploy on Tuesdays and Thursdays.",
                },
            ],
        },
        me["token"],
    )
    assert r.status_code == 200, r.text
    body = r.json()
    # Server may be configured for `fake` (CI default) or `openai`
    # (deployments with OPENAI_API_KEY). The response should surface
    # *some* provider name and the extracted facts should land; the
    # exact provider isn't load-bearing on this test's contract.
    assert body["llm_provider"] in {"fake", "openai", "anthropic"}, body
    assert len(body["written"]) >= 1, body
    keys_written = {row["memory_key"] for row in body["written"]}

    # The keys returned should be the same ones memory.list surfaces. Poll until
    # all written keys are visible (bridges any FINAL-visibility lag under load).
    async def _all_listed():
        lst = _post(
            control_plane_url,
            "/v1/memory.list",
            {
                "org": me["org"],
                "namespace": me["namespace"],
                "agent": "a",
                "limit": 50,
            },
            me["token"],
        )
        if lst.status_code != 200:
            return None
        keys = {e["memory_key"] for e in lst.json()["entries"]}
        return keys if keys_written <= keys else None

    keys_listed = await eventually(
        _all_listed, description="extracted keys to surface in memory.list"
    )
    assert keys_written <= keys_listed, (
        f"extracted keys {keys_written} missing from list {keys_listed}"
    )


@pytest.mark.asyncio
async def test_set_from_messages_empty_returns_no_writes(
    control_plane_url,
    mint_test_token,
) -> None:
    """Empty messages list is a 400 (Pydantic validation): min_length=1."""
    suffix = uuid.uuid4().hex[:6]
    me = minted_identity(mint_test_token, f"sfm-empty-{suffix}")

    r = _post(
        control_plane_url,
        "/v1/memory.set_from_messages",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": "a",
            "messages": [],
        },
        me["token"],
    )
    assert r.status_code in (400, 422), r.text


@pytest.mark.asyncio
async def test_set_from_messages_extra_tags_merge(
    control_plane_url,
    mint_test_token,
) -> None:
    """`extra_tags` are unioned with the per-fact extracted tags."""
    suffix = uuid.uuid4().hex[:6]
    me = minted_identity(mint_test_token, f"sfm-tags-{suffix}")

    r = _post(
        control_plane_url,
        "/v1/memory.set_from_messages",
        {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": "a",
            "user_id": "-",
            "messages": [{"role": "user", "content": "Bowie is my dog and he is seven."}],
            "extra_tags": ["session-2026-05-20"],
        },
        me["token"],
    )
    assert r.status_code == 200, r.text
    written = r.json()["written"]
    assert written
    written_keys = {row["memory_key"] for row in written}

    # Poll until every written key is visible in list, then assert the tag merge.
    async def _all_listed():
        lst = _post(
            control_plane_url,
            "/v1/memory.list",
            {
                "org": me["org"],
                "namespace": me["namespace"],
                "agent": "a",
                "limit": 50,
            },
            me["token"],
        )
        if lst.status_code != 200:
            return None
        by_key = {e["memory_key"]: e for e in lst.json()["entries"]}
        return by_key if written_keys <= set(by_key) else None

    entries_by_key = await eventually(
        _all_listed, description="written keys to surface in memory.list"
    )
    for row in written:
        tags = entries_by_key[row["memory_key"]]["tags"]
        assert "session-2026-05-20" in tags, tags


_DECLARED = "memory_extract_declared_source_class"


def _declared_class(url: str, value: bool | None) -> None:
    """Set the declared-class setting (None removes the override), then wait until every
    server process has adopted it."""
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    change = {"clear": True} if value is None else {"value": value}
    with httpx.Client(base_url=url, timeout=20.0, headers=headers) as c:
        r = c.post("/v1/admin/settings.set", json={"name": _DECLARED, **change})
    assert r.status_code == 200, r.text
    overrides_adopted_sync()


def test_a_declared_class_is_refused_while_off_and_once_on_stored_without_removed_turns(
    control_plane_url,
    mint_test_token,
    ch_client,
) -> None:
    """While memory_extract_declared_source_class is off, a request that declares
    `source_class` is refused; once it is on, its facts are stored with the class, it
    extracts no turn removed from its thread, and one that declares `imported` is
    refused once the namespace stops recording. One test turns the setting off and on:
    it is deployment-wide, and two tests changing it on parallel workers
    (`make test-integration-lite` runs `-n auto`) would each read the other's value."""
    me = minted_identity(mint_test_token, f"sfm-class-{uuid.uuid4().hex[:6]}")
    removed = _removed_turns_thread(control_plane_url, mint_test_token, me)
    _declared_class(control_plane_url, False)
    try:
        _refused_while_off(control_plane_url, me)
        _declared_class(control_plane_url, True)
        _stored_with_the_class(control_plane_url, me)
        _no_removed_turn_extracted(control_plane_url, me, removed, ch_client)
        _forget_retires_only_its_own_sessions_row(control_plane_url, me)
        _refused_once_recording_is_off(control_plane_url, mint_test_token, me)
    finally:
        _declared_class(control_plane_url, None)


def _declared_body(me: dict, batch: str) -> dict:
    return {
        "org": me["org"],
        "namespace": me["namespace"],
        "agent": "a",
        "user_id": "-",
        "messages": [
            {"role": "user", "content": "My dog Bowie is seven years old."},
            {"role": "assistant", "content": "Noted that Bowie is seven."},
        ],
        "extra_tags": [batch],
        "source_class": "imported",
    }


def _refused_while_off(url: str, me: dict) -> None:
    """Refused with 422 and `detail.reason` `declared_source_class_off`, which
    `loom ingest-transcript` reads, and a message that names the setting."""
    body = _declared_body(me, f"import-batch:imp_{uuid.uuid4().hex[:16]}")
    refused = _post(url, "/v1/memory.set_from_messages", body, me["token"])
    assert refused.status_code == 422, refused.text
    detail = refused.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "declared_source_class_off")
    assert _DECLARED in detail["message"]


def _stored_with_the_class(url: str, me: dict) -> None:
    """Every fact the request extracts is stored `imported`, with the request's tags, and
    read back so."""
    batch = f"import-batch:imp_{uuid.uuid4().hex[:16]}"
    body = _declared_body(me, batch)
    r = _post(url, "/v1/memory.set_from_messages", body, me["token"])
    assert r.status_code == 200, r.text
    written = r.json()["written"]
    assert written, r.json()
    for row in written:
        got = _post(
            url,
            "/v1/memory.get_by_id",
            {"org": me["org"], "namespace": me["namespace"], "memory_id": row["memory_id"]},
            me["token"],
        )
        assert got.status_code == 200, got.text
        stored = got.json()
        assert (stored["memory_key"], stored["source_class"]) == (row["memory_key"], "imported")
    tagged = _post(
        url,
        "/v1/memory.list",
        {**{k: body[k] for k in ("org", "namespace", "agent")}, "tags": [batch], "limit": 50},
        me["token"],
    )
    assert tagged.status_code == 200, tagged.text
    assert {e["memory_key"] for e in tagged.json()["entries"]} == {
        row["memory_key"] for row in written
    }


_TURNS = [
    ("ctx-gone", "user", "We talked about the staging deploy.", "undone"),
    ("ctx-live", "assistant", "The staging deploy runs at noon.", "kept"),
    ("gone-1", "user", "My dog Bowie is seven years old.", "undone"),
    ("gone-2", "assistant", "Noted that Bowie is seven.", "undone"),
    ("live-1", "user", "I live in Lisbon.", "kept"),
]


def _removed_turns_thread(url: str, mint_test_token, me: dict) -> str:
    """A session imported in two batches, one of them removed by
    `conversation.undo_import`, whose turns keep their tombstones; its thread id."""
    admin = mint_test_token(org=me["org"], roles=["admin"], subject="test-suite-admin")
    on = _post(
        url,
        "/v1/conversation.set_logging",
        {"org": me["org"], "namespace": me["namespace"], "enabled": True},
        admin,
    )
    assert on.status_code == 200, on.text
    session = f"sess-{uuid.uuid4().hex[:8]}"
    batches = {name: f"imp_{uuid.uuid4().hex[:16]}" for name in ("undone", "kept")}
    for mid, role, content, batch in _TURNS:
        body = {
            "org": me["org"],
            "namespace": me["namespace"],
            "agent": "ingest-cli",
            "thread_id": session,
            "msg_id": mid,
            "role": role,
            "content": content,
            "ts": "2026-01-05T10:00:00+00:00",
            "metadata": {"import_batch": batches[batch], "source": "claude-code"},
        }
        r = _post(url, "/v1/conversation.import", body, me["token"])
        assert r.status_code == 200 and r.json()["stored"] is True, r.text
    for _ in range(5):
        r = _post(
            url,
            "/v1/conversation.undo_import",
            {"org": me["org"], "namespace": me["namespace"], "batch_id": batches["undone"]},
            me["token"],
        )
        assert r.status_code == 200, r.text
        if not r.json()["more"]:
            break
    return session


def _no_removed_turn_extracted(url: str, me: dict, session: str, ch_client) -> None:
    """A turn `conversation.undo_import` removed keeps its tombstone, and an importer reads
    it as one not stored yet, so a later import sends it again. A request that declares a
    class extracts none of those turns: one that holds only removed turns answers
    without queueing anything, and one that mixes them queues only the live turns, and
    the live earlier turns of its context."""

    def message(mid: str) -> dict:
        _, role, content, _ = next(t for t in _TURNS if t[0] == mid)
        return {"role": role, "content": content, "msg_id": mid}

    request = {
        "org": me["org"],
        "namespace": me["namespace"],
        "agent": "ingest-cli",
        "user_id": "-",
        "session_id": session,
        "source_class": "imported",
        "defer": True,
    }
    only_removed = {**request, "messages": [message("gone-1"), message("gone-2")]}
    r = _post(url, "/v1/memory.set_from_messages", only_removed, me["token"])
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["deferred"], out["queue_id"], out["written"]) == (False, "", []), out

    mixed = {
        **request,
        "messages": [message("gone-1"), message("live-1"), message("gone-2")],
        "last_messages": [message("ctx-gone"), message("ctx-live")],
    }
    r = _post(url, "/v1/memory.set_from_messages", mixed, me["token"])
    assert r.status_code == 200, r.text
    queue_id = r.json()["queue_id"]
    assert r.json()["deferred"] is True and queue_id, r.json()
    [(payload,)] = ch_client.query(
        "SELECT argMax(payload, version) FROM loom.memory_extraction_queue "
        "WHERE org = {org:String} AND namespace = {ns:String} AND queue_id = {q:String}",
        parameters={"org": me["org"], "ns": me["namespace"], "q": queue_id},
    ).result_rows
    queued = json.loads(payload)
    assert [m["msg_id"] for m in queued["messages"]] == ["live-1"]
    assert [m["msg_id"] for m in queued["last_messages"]] == ["ctx-live"]


def _forget_retires_only_its_own_sessions_row(url: str, me: dict) -> None:
    """A request to forget in a declared window retires the row an earlier declared window
    of its own session stored, which then reads as missing, and leaves the rows of the
    same key that another session of the import's agent, and another agent, stored: what
    the user said there may postdate the request. Those rows carry the same declared
    class, so only the read under the request's exact identity keeps them live. Every
    row is read back by its id."""
    who = {"org": me["org"], "namespace": me["namespace"], "user_id": "-"}
    window = {**who, "agent": "ingest-cli", "session_id": "s1", "source_class": "imported"}
    stated = "My dog Bowie is seven years old."
    said = [
        {"role": "user", "content": f"We moved here last spring. {stated}"},
        {"role": "assistant", "content": "Noted."},
    ]
    first = _post(url, "/v1/memory.set_from_messages", {**window, "messages": said}, me["token"])
    assert first.status_code == 200, first.text

    def read(memory_id: str) -> dict:
        body = {"org": me["org"], "namespace": me["namespace"], "memory_id": memory_id}
        r = _post(url, "/v1/memory.get_by_id", body, me["token"])
        assert r.status_code == 200, r.text
        return r.json()

    stored = [read(w["memory_id"]) for w in first.json()["written"]]
    [own] = [row for row in stored if "Bowie" in str(row["value"])]
    assert (own["session_id"], own["source_class"]) == ("s1", "imported"), own
    key, kept = own["memory_key"], []
    for agent, session in (("ingest-cli", "s2"), ("claude-code", "s1")):
        body = {
            **who,
            "agent": agent,
            "session_id": session,
            "memory_key": key,
            "value": stated,
            "source_class": "imported",
        }
        r = _post(url, "/v1/memory.set", body, me["token"])
        assert r.status_code == 200, r.text
        kept.append(r.json()["memory_id"])
    asked = [{"role": "user", "content": "Please forget that my dog Bowie is seven years old."}]
    forget = _post(url, "/v1/memory.set_from_messages", {**window, "messages": asked}, me["token"])
    assert forget.status_code == 200, forget.text
    out = forget.json()
    assert (out["forgotten"], out["forgotten_keys"]) == (1, [key]), out
    assert read(own["memory_id"])["found"] is False
    for memory_id in kept:
        row = read(memory_id)
        got = (row["found"], row["memory_key"], row["value"], row["source_class"])
        assert got == (True, key, stated, "imported"), row


def _refused_once_recording_is_off(url: str, mint_test_token, me: dict) -> None:
    """Once the namespace stops recording conversations, a request that declares
    `imported` is refused with 422 and `detail.reason` `logging_disabled`, which `loom
    ingest-transcript` reads to stop before it writes the window's turns."""
    admin = mint_test_token(org=me["org"], roles=["admin"], subject="test-suite-admin")
    off = _post(
        url,
        "/v1/conversation.set_logging",
        {"org": me["org"], "namespace": me["namespace"], "enabled": False},
        admin,
    )
    assert off.status_code == 200, off.text
    body = {
        **_declared_body(me, f"import-batch:imp_{uuid.uuid4().hex[:16]}"),
        "messages": [
            {"role": "user", "content": "I keep my bike in the hallway."},
            {"role": "assistant", "content": "Noted that your bike is in the hallway."},
        ],
        "defer": True,
    }
    r = _post(url, "/v1/memory.set_from_messages", body, me["token"])
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert (detail["code"], detail["reason"]) == ("VALIDATION_FAILED", "logging_disabled")
