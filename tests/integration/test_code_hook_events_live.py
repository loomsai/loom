"""code.hook_events over HTTP: a viewer's batch is stored once per event, with the session,
client and actor of the request, and posting it again adds no row. A `user_id` erasure
deletes the poster's events and no other actor's; a `namespace` erasure deletes every
event, and its residue census is clean."""

from __future__ import annotations

import secrets
import time
import uuid
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.slow  # two erasure sagas

_COLS = (
    "actor, toString(event_id), toUnixTimestamp64Milli(ts), tool, path, start_line, end_line, pattern, "
    "toString(decision), reason, tokens, answer_tokens, answer_op, answer_tool, as_of_commit, "
    "base_commit, follows_event, follows_trace, toString(follow), trace_run_id, redacted, "
    "hook_version, agent, user_id, session_id, client"
)
_FINAL = (
    " SETTINGS do_not_merge_across_partitions_select_final = 1,"
    " use_skip_indexes_if_final_exact_mode = 0, optimize_move_to_prewhere_if_final = 1"
)
_SHA = "a" * 40


def _post(
    base: str, token: str, op: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=120.0) as c:
        return c.post(
            f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}", **(headers or {})}
        )


def _event_id(ts_ms: int) -> str:
    return f"{ts_ms:012x}{secrets.token_hex(4)}"


def _rows(ch: Any, org: str, ns: str, *, final: bool) -> list[tuple[Any, ...]]:
    sql = (
        f"SELECT {_COLS} FROM loom.code_hook_events{' FINAL' if final else ''} "
        "WHERE org = {org:String} AND namespace = {ns:String} ORDER BY actor, event_id"
    )
    return ch.query(sql + (_FINAL if final else ""), parameters={"org": org, "ns": ns}).result_rows


def _erase(base: str, admin: str, org: str, scope_type: str, value: str) -> dict[str, Any]:
    body = {"org": org, "scope_type": scope_type, "scope_value": value, "requester": "ops@x.com"}
    r = _post(base, admin, "erasure.request", body)
    assert r.status_code == 200, r.text
    result = r.json()
    assert result["status"] == "completed", result
    return result


def test_hook_events_are_stored_once_and_erased_by_poster_and_namespace(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    org, ns = unique_org("code-hook"), "code-hook"
    alice, bob = f"alice-{uuid.uuid4().hex[:6]}", f"bob-{uuid.uuid4().hex[:6]}"

    def viewer(subject: str) -> str:
        return mint_test_token(
            org=org, namespaces=[ns], roles=["viewer"], subject=subject, is_service_account=False
        )

    now = int(time.time() * 1000)
    answered = {
        "event_id": _event_id(now - 3000),
        "ts_ms": now - 3000,
        "tool": "Read",
        "path": "./src/app.py",
        "start_line": 1,
        "end_line": 40,
        "decision": "answered",
        "tokens": 900,
        "answer_tokens": 120,
        "answer_op": "code.outline",
        "answer_tool": "code.read",
        "as_of_commit": _SHA,
        "trace_run_id": "run-hook-1",
    }
    local = {
        "event_id": _event_id(now - 2000),
        "ts_ms": now - 2000,
        "tool": "Grep",
        "path": "src",
        "pattern": "needle",
        "decision": "ran_locally",
        "reason": "modified",
        "tokens": 50,
        "base_commit": _SHA,
    }
    rerun = {
        "event_id": _event_id(now - 1000),
        "ts_ms": now - 1000,
        "tool": "Read",
        "path": "src/app.py",
        "decision": "ran_locally",
        "reason": "repeat_allowed",
        "follows_event": answered["event_id"],
        "follow": "re_ran",
    }
    unknown = {**local, "event_id": _event_id(now), "ts_ms": now, "reason": "no_such_reason"}
    batch = {
        "org": org,
        "namespace": ns,
        "session_id": "sess-hook-1",
        "client": "codex",
        "hook_version": "1.2.3",
        "events": [answered, local, rerun, unknown],
    }
    want = {"recorded": 3, "dropped": 1, "dropped_reasons": {"unknown_reason": 1}}
    for _ in range(2):  # the second post is a retry after a lost reply
        r = _post(control_plane_url, viewer(alice), "code.hook_events", batch)
        assert r.status_code == 200, r.text
        assert r.json() == want

    stored = _rows(ch_client, org, ns, final=True)
    assert _rows(ch_client, org, ns, final=False) == stored, "the retry's block was dropped"
    tail = ("1.2.3", "-", "-", "sess-hook-1", "codex")
    assert stored == [
        (
            f"human:{alice}",
            answered["event_id"],
            now - 3000,
            "Read",
            "src/app.py",
            1,
            40,
            "",
            "answered",
            "",
            900,
            120,
            "code.outline",
            "code.read",
            _SHA,
            "",
            "",
            "",
            "none",
            "run-hook-1",
            0,
            *tail,
        ),
        (
            f"human:{alice}",
            local["event_id"],
            now - 2000,
            "Grep",
            "src",
            0,
            0,
            "needle",
            "ran_locally",
            "modified",
            50,
            0,
            "",
            "",
            "",
            _SHA,
            "",
            "",
            "none",
            "",
            0,
            *tail,
        ),
        (
            f"human:{alice}",
            rerun["event_id"],
            now - 1000,
            "Read",
            "src/app.py",
            0,
            0,
            "",
            "ran_locally",
            "repeat_allowed",
            0,
            0,
            "",
            "",
            "",
            "",
            answered["event_id"],
            "",
            "re_ran",
            "",
            0,
            *tail,
        ),
    ]

    # Another person's event, with its client from the request header.
    theirs = {**local, "event_id": _event_id(now - 500), "ts_ms": now - 500}
    body = {"org": org, "namespace": ns, "session_id": "sess-hook-2", "events": [theirs]}
    r = _post(control_plane_url, viewer(bob), "code.hook_events", body, {"X-Loom-Client": "cursor"})
    assert r.status_code == 200 and r.json()["recorded"] == 1, r.text

    admin = mint_test_token(org=org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    result = _erase(control_plane_url, admin, org, "user_id", alice)
    steps = {s["step"]: s for s in result["steps"]}
    assert steps["code_search_trace.delete"]["rows_affected"] == 3
    left = _rows(ch_client, org, ns, final=False)
    assert [(row[0], row[1], row[-2], row[-1]) for row in left] == [
        (f"human:{bob}", theirs["event_id"], "sess-hook-2", "cursor")
    ]

    result = _erase(control_plane_url, admin, org, "namespace", ns)
    assert _rows(ch_client, org, ns, final=False) == []
    r = _post(control_plane_url, admin, "erasure.status", {"erasure_id": result["erasure_id"]})
    assert r.status_code == 200, r.text
    status = r.json()
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0 and "loom.code_hook_events" not in status["residue"]
