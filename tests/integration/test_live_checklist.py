# ruff: noqa: F811 — the fixtures are imported and named in signatures
"""The read-only checklist against real ClickHouse users on the test's own server, through
the real HTTP router in this process: each misconfigured user is refused with the item it
fails and nothing is stored, both kinds of read-only user register, many objects read at
once pass, and a grant added after registration refuses the source on the next check pass,
which then stops serving it and posts a notice into the namespace's reminder inbox."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import pytest

from tests.integration._live_targets import (  # noqa: F401 — fixture reuse
    LiveTargets,
    head,
    live_targets,
    post,
    readonly_one,
    readonly_two,
    served,
    store,
    token,
)
from tests.integration._resources import unique_org

pytestmark = pytest.mark.lite_differs(
    "creates ClickHouse users; chDB runs every statement as its one user"
)


def _misconfigured(targets: LiveTargets, case: str) -> dict[str, Any]:
    """The user of `case`: a good one with one thing wrong."""
    profile = readonly_one(targets.version)
    grants: list[str] = []
    quota = True
    match case:
        case "rw":
            profile["readonly"] = "readonly = 0"
        case "ddl":
            profile["allow_ddl"] = "allow_ddl = 1"
        case "raisable_time":
            profile["max_execution_time"] = "max_execution_time = 60 CHANGEABLE_IN_READONLY"
        case "overflow_break":
            profile["result_overflow_mode"] = "result_overflow_mode = 'break'"
        case "no_quota":
            quota = False
        case "temp_table":
            grants.append("GRANT CREATE TEMPORARY TABLE ON *.* TO {user}")
        case "dictget":
            grants.append("GRANT dictGet ON *.* TO {user}")
        case "url_fn":
            grants.append("GRANT URL ON *.* TO {user}")
        case "s3_fn":
            grants.append("GRANT S3 ON *.* TO {user}")
        case "file_fn":
            grants.append("GRANT FILE ON *.* TO {user}")
        case "remote_no_cluster":
            grants.append("GRANT REMOTE ON *.* TO {user}")
        case "grant_option":
            grants.append("GRANT SELECT ON {db}.events TO {user} WITH GRANT OPTION")
        case "admin_option":
            role = targets.role("live_admin_role")
            grants += [f"GRANT {role} TO {{user}} WITH ADMIN OPTION"]
            grants += [f"SET DEFAULT ROLE {role} TO {{user}}"]
        case "non_default_role":
            role = targets.role("live_other_role")
            grants += [f"GRANT SELECT ON {{db}}.events TO {role}", f"GRANT {role} TO {{user}}"]
            grants += ["SET DEFAULT ROLE NONE TO {user}"]
    return targets.user(f"live_{case}", profile=profile, quota=quota, grants=grants)


_CASES = {
    "rw": "readonly",
    "ddl": "ddl",
    "raisable_time": "limits",
    "overflow_break": "limits",
    "no_quota": "quota",
    "temp_table": "grants",
    "dictget": "grants",
    "url_fn": "grants",
    "s3_fn": "grants",
    "file_fn": "grants",
    "remote_no_cluster": "grants",
    "grant_option": "grants",
    "admin_option": "grants",
    "non_default_role": "grants",
}
_NUMBERS = {"readonly": 4, "ddl": 5, "limits": 6, "grants": 7, "quota": 8}


async def _add(served: Any, mint: Any, user: dict[str, Any], label: str) -> tuple[str, Any]:
    org, ns = unique_org(label), "analytics"
    body = {"org": org, "namespace": ns, "name": "events", **user}
    return org, await post(served, token(mint, org, ns, "admin"), "live.source.add", body)


def _failing(answer: Any) -> list[tuple[int, str]]:
    return [(c["item"], c["code"]) for c in answer.json()["detail"]["checks"] if not c["ok"]]


@pytest.mark.parametrize("case", sorted(_CASES))
async def test_each_misconfigured_user_refused(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, case: str
) -> None:
    user = _misconfigured(live_targets, case)
    org, refused = await _add(served, mint_test_token, user, "live-misconfigured")
    assert refused.status_code == 422, refused.text[:500]
    assert refused.json()["detail"]["reason"] == "checklist"
    code = _CASES[case]
    assert (_NUMBERS[code], code) in _failing(refused), refused.text[:800]
    assert user["credential"] not in refused.text
    assert await head(org, "analytics", "events") is None


@pytest.mark.parametrize("kind", ["readonly_one", "readonly_two"])
async def test_good_users_register_pending(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, kind: str
) -> None:
    profile = readonly_one(live_targets.version) if kind == "readonly_one" else readonly_two()
    user = live_targets.user(f"live_ok_{kind}", profile=profile)
    org, added = await _add(served, mint_test_token, user, "live-good")
    assert added.status_code == 200, added.text[:800]
    assert added.json()["check_state"] == "pending"
    row = await head(org, "analytics", "events")
    assert row is not None
    [described] = json.loads(row["objects_json"])
    assert {c["name"]: c["comment"] for c in described["columns"]} == {
        "day": "the day",
        "n": "events that day",
    }


@pytest.mark.parametrize("inherits", [True, False])
async def test_a_named_live_profile_must_be_enabled(
    served: Any,
    live_targets: LiveTargets,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    inherits: bool,
) -> None:
    """With LOOM_CH_PROFILE_LIVE set, the user must have that profile enabled: an inherited
    one counts (enabledProfiles), and a user without it is refused on item 11."""
    from server.settings import settings

    live = f"live_work_{live_targets.suffix}"
    live_targets.run(
        f"CREATE SETTINGS PROFILE {live} SETTINGS priority = 5",
        f"DROP SETTINGS PROFILE IF EXISTS {live}",
    )
    monkeypatch.setattr(settings, "ch_profile_live", live)
    profile = readonly_one(live_targets.version)
    if inherits:
        profile = {"inherit": f"INHERIT '{live}'", **profile}
    user = live_targets.user("live_profiled", profile=profile)
    org, answer = await _add(served, mint_test_token, user, "live-profile")
    if inherits:
        assert answer.status_code == 200, answer.text[:800]
        assert answer.json()["check_state"] == "pending"
        return
    assert answer.status_code == 422, answer.text[:500]
    assert _failing(answer) == [(11, "profile")]
    [item] = [c for c in answer.json()["detail"]["checks"] if c["code"] == "profile"]
    assert live in item["sentence"] and item["statement"] == (
        f"INHERIT '{live}' in the user's settings profile"
    )
    assert await head(org, "analytics", "events") is None


async def test_readonly_changeable_refused(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    profile = readonly_one(live_targets.version)
    profile["readonly"] = "readonly = 1 MIN 0 MAX 1 CHANGEABLE_IN_READONLY"
    user = live_targets.user("live_ro_changeable", profile=profile)
    _, refused = await _add(served, mint_test_token, user, "live-ro-changeable")
    assert refused.status_code == 422 and (4, "readonly") in _failing(refused), refused.text[:800]


async def test_pinned_limit_pair(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    """The second name of each pair pins it as the first does."""
    profile = readonly_one(live_targets.version)
    profile["max_rows_to_read"] = "max_bytes_to_read = 100000000000"
    profile["max_result_rows"] = "max_result_bytes = 100000000"
    user = live_targets.user("live_pair", profile=profile)
    _, added = await _add(served, mint_test_token, user, "live-pair")
    assert added.status_code == 200, added.text[:800]


async def test_objects_read_at_once_on_one_client_pass(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    """Item 10 reads the objects `max_in_flight` at once on the login's client, which
    holds no session that would run one statement at a time."""
    db = live_targets.database
    tables = [f"t{n}" for n in range(8)]
    for t in tables:
        live_targets.ch.command(f"CREATE TABLE {db}.{t} (n UInt64) ENGINE = MergeTree ORDER BY n")
    user = live_targets.user(
        "live_many", grants=[f"GRANT SELECT ON {{db}}.{t} TO {{user}}" for t in tables]
    )
    objects = [f"{db}.events", *(f"{db}.{t}" for t in tables)]
    body = {**user, "objects": objects, "limits": {"max_in_flight": 4}}
    org, added = await _add(served, mint_test_token, body, "live-many")
    assert added.status_code == 200, added.text[:800]
    row = await head(org, "analytics", "events")
    assert row is not None
    assert sorted(o["object"] for o in json.loads(row["objects_json"])) == sorted(objects)


async def test_processes_without_row_policy_refused(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    """A user that reads other users' statements fails item 7; one under a row policy, or
    one that cannot read the table, passes."""
    grant = ["GRANT SELECT ON system.processes TO {user}"]
    open_user = live_targets.user("live_procs_open", grants=grant)
    _, refused = await _add(served, mint_test_token, open_user, "live-procs-open")
    assert refused.status_code == 422 and _failing(refused) == [(7, "grants")], refused.text[:800]
    assert "system.processes" in refused.json()["detail"]["message"]

    own = live_targets.user("live_procs_own", grants=grant)
    name, ch = own["login"], live_targets.ch
    # Everyone else keeps reading every row while the policy exists: the server's
    # users_without_row_policies_can_read_rows may be off. Made first, dropped last.
    ch.command(
        f"CREATE ROW POLICY {name}_others ON system.processes USING 1 AS PERMISSIVE "
        f"TO ALL EXCEPT {name}"
    )
    try:
        ch.command(
            f"CREATE ROW POLICY {name}_own ON system.processes USING user = currentUser() TO {name}"
        )
        try:
            _, added = await _add(served, mint_test_token, own, "live-procs-own")
            assert added.status_code == 200, added.text[:800]
        finally:
            ch.command(f"DROP ROW POLICY IF EXISTS {name}_own ON system.processes")
    finally:
        ch.command(f"DROP ROW POLICY IF EXISTS {name}_others ON system.processes")


async def test_checks_ignore_global_invalid_setting_action(
    served: Any, live_targets: LiveTargets, mint_test_token: Any
) -> None:
    from clickhouse_connect import common

    good = live_targets.user("live_any_action")
    bad = _misconfigured(live_targets, "raisable_time")
    before = common.get_setting("invalid_setting_action")
    try:
        for action in ("send", "error"):
            common.set_setting("invalid_setting_action", action)
            _, added = await _add(served, mint_test_token, good, "live-action")
            assert added.status_code == 200, (action, added.text[:800])
            _, refused = await _add(served, mint_test_token, bad, "live-action")
            assert _failing(refused) == [(6, "limits")], (action, refused.text[:800])
    finally:
        common.set_setting("invalid_setting_action", before)


async def _reminded(served: Any, mint: Any, org: str, ns: str) -> str:
    """The namespace registered, owning an inbox it names for its reminders."""
    inbox = "live-notices"
    bearer = mint(org=org, namespaces=[ns], roles=["admin", "writer"], subject="owner@example.com")
    for op, body in (
        ("namespace.register", {"owner_email": "owner@example.com"}),
        ("inbox.register", {"inbox": inbox, "owner_agent": "live-owner"}),
        ("namespace.register", {"owner_email": "owner@example.com", "reminder_inbox": inbox}),
    ):
        answer = await post(served, bearer, op, {"org": org, "namespace": ns, **body})
        assert answer.status_code == 200, (op, answer.text[:500])
    return inbox


async def test_insert_grant_after_registration_refuses_on_next_pass(
    served: Any, live_targets: LiveTargets, mint_test_token: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import get_client, own_write_reads
    from server.live.app import broker, registrations
    from server.live.domain import checks
    from server.live.domain.model import SourceRow
    from server.live.store import sources
    from server.live.workers import checks as check_pass
    from server.tasks.app import inbox_notices
    from tests.fixtures.live.engine import ScriptedEngine
    from tests.fixtures.live.registrations import leg, reach

    user = live_targets.user("live_ok_grant", profile=readonly_two())
    org, added = await _add(served, mint_test_token, user, "live-grant")
    assert added.status_code == 200, added.text[:800]
    inbox = await _reminded(served, mint_test_token, org, "analytics")
    row = await head(org, "analytics", "events")
    assert row is not None
    # Approval's stand-in: ready, with an approved spec and a passing golden item.
    golden = json.loads(row["check_items"]) + checks.items_of([checks.result("golden", True)])
    await sources.insert(
        row
        | {
            "version": int(row["version"]) + 1,
            "check_state": "ready",
            "active_spec": "d1",
            "check_items": json.dumps(golden),
            "checked_at": row["checked_at"].replace(year=2000),
        }
    )
    registrations.invalidate(org, "analytics", "events")
    live_targets.ch.command(f"GRANT INSERT ON {live_targets.database}.events TO {user['login']}")

    due = sources.due_for_check

    async def only_this_org(*args: Any, **kw: Any) -> list[dict[str, Any]]:
        return [r for r in await due(*args, **kw) if r["org"] == org]

    monkeypatch.setattr(sources, "due_for_check", only_this_org)
    # The inbox notice is delivered in the background: its outcome, once it ran.
    sent: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
    deliver = inbox_notices.deliver

    async def delivered(notice: Any) -> bool:
        wrote = await deliver(notice)
        sent.set_result(wrote)
        return wrote

    monkeypatch.setattr(inbox_notices, "deliver", delivered)
    with own_write_reads():
        out = await check_pass.run_pass()
        after = await head(org, "analytics", "events")
        notices = await get_client().query_all(
            "SELECT subject FROM loom.audit_log WHERE org = {org:String} "
            "AND event_type = 'live.source.notice'",
            params={"org": org},
        )
        assert await asyncio.wait_for(sent, timeout=30)
        events = await get_client().query_all(
            "SELECT actor, patch, note FROM loom.task_events WHERE org = {org:String} "
            "AND inbox = {inbox:String} AND event = 'live.source.refused'",
            params={"org": org, "inbox": inbox},
        )
    assert out["checked"] == 1 and out["refused"] == 1
    assert after is not None and after["check_state"] == "refused"
    items = {c["code"]: c["ok"] for c in json.loads(after["check_items"])}
    assert items["grants"] is False and items["golden"] is True
    assert after["check_ok_at"] == row["check_ok_at"]
    [notice] = notices
    assert json.loads(notice["subject"])["items"] == ["grants"]
    [event] = events
    assert event["actor"] == "process:live_check"
    assert json.loads(event["patch"]) == {
        "namespace": "analytics",
        "source": "events",
        "items": ["grants"],
    }
    assert event["note"].startswith(
        "Live source events in analytics stopped serving: its checklist failed (grants)."
    )

    engine = ScriptedEngine()
    reg = SourceRow.of(after).registration()
    [result] = await broker.run([leg(reg, engine)], time.monotonic() + 2, reach(org=org))
    assert (result.state, result.reason) == ("unavailable", "registration_refused")
    assert engine.calls["live:events"] == 0
