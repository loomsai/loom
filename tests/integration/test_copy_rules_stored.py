"""Copy rules against a running server and a real table: a rule is saved, listed,
enabled, revised and deleted over HTTP and through `loom call` with every stored field
read back, and two people saving one new id at once leave one owner. A rule's owner
consents to a schedule for the revision the rule is at: the consent is stored, kept by
a pause, and ended by a change of the conditions, a delete, and a row written without
the schedule columns. A consent is stored only for an owner who reaches both namespaces
through grants, on a server that requires sign-in: those tests skip elsewhere, where a
consent is refused with no retry time. The list answers each rule's stored last
unattended run and when the rule is next due, and the run's reason only to the rule's
owner and to a reader of its source.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._resources import (  # noqa: E402
    decides_as_single_user,
    past_rate_limit,
    unique_org,
)

_ROW = (
    "SELECT * FROM loom.memory_copy_rules FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND rule_id = {rule:String}"
)


def person(org: str, namespaces: list[str], subject: str, role: str = "writer") -> str:
    """A token of a signed-in person, which a copy rule's owner must be."""
    from server.auth.jwt import mint_token

    return mint_token(
        subject=subject,
        org=org,
        namespaces=namespaces,
        roles=[role],
        ttl_seconds=600,
        is_service_account=False,
    )


def post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=60.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def ok(base: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = post(base, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def needs_sign_in(base: str) -> None:
    """Skip on a server that does not require sign-in. Nothing there vouches for the
    person a schedule would run for, so it stores no consent."""
    with httpx.Client(base_url=base, timeout=30.0) as c:
        if c.post("/v1/memory.copy_rule.list", json={}).status_code != 401:
            pytest.skip("needs a server that enforces auth (LOOM_AUTH_REQUIRED=true)")


def grant_owner(base: str, org: str, subject: str, source: str, destination: str) -> None:
    """What a consent to a schedule needs of the rule's owner beside the token: a viewer
    grant on the source and a writer grant on the destination, made by an administrator
    of the org on a server that requires sign-in."""
    needs_sign_in(base)
    admin = person(org, ["*"], "boss", "org_admin")
    for namespace, role in ((source, "viewer"), (destination, "writer")):
        scope = {"org": org, "namespace": namespace}
        ok(base, admin, "namespace.register", {**scope, "owner_email": "boss"})
        ok(base, admin, "grants.create", {**scope, "subject": subject, "role": role})


def _insert(ch_client: Any, table: str, row: dict[str, Any]) -> None:
    ch_client.insert(table, [list(row.values())], column_names=list(row))


def _stored(ch_client: Any, org: str, namespace: str, rule_id: str) -> dict[str, Any]:
    [row] = ch_client.query(
        _ROW, parameters={"org": org, "ns": namespace, "rule": rule_id}
    ).named_results()
    return dict(row)


def test_a_rule_round_trips_through_http_and_loom_call(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from loom import cli

    org, tag = unique_org("copy-rules"), uuid.uuid4().hex[:6]
    team, source = f"team-{tag}", f"notes-{tag}"
    alice = person(org, [team, source], "alice")
    reader = mint_test_token(org=org, namespaces=[team], roles=["viewer"], subject="sa:reader")
    scope = {"org": org, "namespace": team}
    conditions = {
        "memory_type": "semantic",
        "key_prefix": "runbook/",
        "tags_all": ["runbook", "approved"],
        "tags_any": ["oncall"],
        "pinned": True,
        "verified": True,
        "updated_within_days": 30,
        "agent": "notes-writer",
    }
    stored_conditions = {**conditions, "tags_all": ["approved", "runbook"]}
    rule = {"rule_id": "runbooks", "from_namespace": source, "conditions": conditions}

    def loom_call(op: str, *args: str) -> dict[str, Any]:
        capsys.readouterr()
        argv = ["call", op, *args, "--org", org, "--namespace", team]
        assert cli.main([*argv, "--server", control_plane_url]) == 0
        return dict(json.loads(capsys.readouterr().out))

    saved = ok(control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule})
    first = saved["rule"]
    assert saved["revised"] is True
    assert {k: v for k, v in first.items() if k not in ("created_at", "updated_at")} == {
        "rule_id": "runbooks",
        "from_namespace": source,
        "conditions": stored_conditions,
        "enabled": False,
        "revision": 1,
        "owner": "alice",
        "readable": True,
        "schedule": None,
        "executed_as": "copy_rule:runbooks@1",
        "last_run": None,
        "next_due": None,
    }
    assert first["created_at"] == first["updated_at"]
    row = _stored(ch_client, org, team, "runbooks")
    assert {k: row[k] for k in row if k not in ("created_at", "updated_at", "version")} == {
        "org": org,
        "namespace": team,
        "rule_id": "runbooks",
        "revision": 1,
        "owner": "alice",
        "enabled": False,
        "from_namespace": source,
        "conditions": json.dumps(stored_conditions, sort_keys=True, separators=(",", ":")),
        "tombstoned_at": None,
        "schedule_hours": 0,
        "schedule_revision": 0,
        "schedule_consented_at": None,
    }
    assert row["version"] > 0 and row["created_at"] == row["updated_at"]

    # A viewer of the destination who does not read the source lists it with the source
    # unnamed; the CLI, called as the owner, lists it whole.
    unnamed = {**first, "from_namespace": ""}
    assert ok(control_plane_url, reader, "memory.copy_rule.list", scope)["rules"] == [unnamed]
    monkeypatch.setenv("LOOM_API_KEY", alice)
    assert loom_call("memory.copy_rule.list", "rule_id=runbooks")["rules"] == [first]
    assert loom_call("memory.copy_rule.list", "rule_id=absent")["rules"] == []

    # Enabling keeps the revision; changed conditions raise it; an identical body writes nothing.
    enabled = loom_call(
        "memory.copy_rule.set",
        "rule_id=runbooks",
        f"from_namespace={source}",
        f"conditions:={json.dumps(conditions)}",
        "enabled:=true",
    )
    assert (enabled["revised"], enabled["rule"]["revision"], enabled["rule"]["enabled"]) == (
        False,
        1,
        True,
    )
    assert enabled["rule"]["created_at"] == first["created_at"]
    version = _stored(ch_client, org, team, "runbooks")["version"]
    again = ok(control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule, "enabled": True})
    assert again == enabled
    assert _stored(ch_client, org, team, "runbooks")["version"] == version
    narrower = {"key_prefix": "runbook/db/"}
    revised = ok(
        control_plane_url,
        alice,
        "memory.copy_rule.set",
        {**scope, **rule, "conditions": narrower, "enabled": True},
    )
    assert (revised["revised"], revised["rule"]["revision"]) == (True, 2)
    assert revised["rule"]["conditions"] == narrower
    assert revised["rule"]["created_at"] == first["created_at"]
    row = _stored(ch_client, org, team, "runbooks")
    assert (row["revision"], row["enabled"], row["conditions"]) == (
        2,
        True,
        '{"key_prefix":"runbook/db/"}',
    )

    # A viewer cannot delete; the owner can, once.
    by_id = {**scope, "rule_id": "runbooks"}
    refused = post(control_plane_url, reader, "memory.copy_rule.delete", by_id)
    assert refused.status_code == 403, refused.text
    assert loom_call("memory.copy_rule.delete", "rule_id=runbooks") == {
        "rule_id": "runbooks",
        "deleted": True,
    }
    assert ok(control_plane_url, reader, "memory.copy_rule.list", scope)["rules"] == []
    tombstone = _stored(ch_client, org, team, "runbooks")
    assert tombstone["tombstoned_at"] is not None
    assert (tombstone["revision"], tombstone["owner"], tombstone["from_namespace"]) == (
        2,
        "alice",
        source,
    )
    gone = ok(control_plane_url, alice, "memory.copy_rule.delete", by_id)
    assert gone == {"rule_id": "runbooks", "deleted": False}
    missing = post(control_plane_url, alice, "memory.copy_rule.delete", {**scope, "rule_id": "no"})
    assert (missing.status_code, missing.json()["detail"]["code"]) == (404, "RESOURCE_NOT_FOUND")
    # Saved again, the id starts above the deleted rule's revision.
    anew = ok(control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule})
    assert (anew["rule"]["revision"], anew["rule"]["enabled"], anew["revised"]) == (3, False, True)


def test_a_rule_needs_a_person_who_reads_its_source(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """A service account, a caller with no token on a server that requires a person, and
    a person who cannot read the source store nothing; on a single-user server only this
    machine reaches, the caller with no token is `you`. A source that does not exist
    answers as an unreadable one."""
    org, tag = unique_org("copy-rules"), uuid.uuid4().hex[:6]
    team, source, private = f"team-{tag}", f"notes-{tag}", f"private-{tag}"
    scope = {"org": org, "namespace": team}
    rule = {"rule_id": "runbooks", "from_namespace": source, "conditions": {"pinned": True}}
    alice = person(org, [team, source], "alice")
    robot = mint_test_token(org=org, namespaces=[team, source], roles=["writer"], subject="sa:bot")
    owner = mint_test_token(org=org, namespaces=[private], roles=["writer"], subject="sa:owner")
    fact = {"agent": "w", "memory_key": "k", "value": "the private namespace holds a row"}
    ok(control_plane_url, owner, "memory.set", {"org": org, "namespace": private, **fact})

    def code(r: httpx.Response) -> tuple[int, str]:
        return r.status_code, r.json()["detail"]["code"]

    by_robot = post(control_plane_url, robot, "memory.copy_rule.set", {**scope, **rule})
    assert code(by_robot) == (403, "AUTH_INSUFFICIENT"), by_robot.text
    # Into a namespace of its own, so the team's rows below are the refusals' alone.
    mine = {"org": org, "namespace": f"mine-{tag}"}
    with httpx.Client(base_url=control_plane_url, timeout=60.0) as c:
        signed_out = c.post("/v1/memory.copy_rule.set", json={**mine, **rule})
    if decides_as_single_user(control_plane_url):
        assert signed_out.status_code == 200, signed_out.text
        assert signed_out.json()["rule"]["owner"] == "you", signed_out.text
    else:
        assert signed_out.status_code in (401, 403), signed_out.text
    answers = {}
    for name in (private, f"absent-{tag}"):
        r = post(
            control_plane_url,
            alice,
            "memory.copy_rule.set",
            {**scope, **rule, "from_namespace": name},
        )
        assert code(r) == (403, "AUTH_INSUFFICIENT"), r.text
        answers[name] = r.json()["detail"]["message"].replace(name, "<source>")
    assert len(set(answers.values())) == 1, answers
    for bad in ({"colour": "x"}, {}, {"agent": "a"}, {"memory_type": "profile"}):
        r = post(
            control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule, "conditions": bad}
        )
        assert code(r) == (422, "VALIDATION_FAILED"), r.text
    # The refusals stored nothing; a save that lands is the only row.
    ok(control_plane_url, alice, "memory.copy_rule.set", {**scope, **rule})
    rows = ch_client.query(
        "SELECT rule_id, owner FROM loom.memory_copy_rules "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": team},
    ).result_rows
    assert rows == [("runbooks", "alice")]


def test_two_saves_of_one_new_id_leave_one_owner(control_plane_url: str, ch_client: Any) -> None:
    """Two people save one new rule id at the same moment, eight times. Each round
    ends with one live rule that is one caller's whole body, and the other caller is
    refused: 403 once the first row is stored, or 503 when the claim was not free in time."""
    org, tag = unique_org("copy-rules"), uuid.uuid4().hex[:6]
    team, source = f"team-{tag}", f"notes-{tag}"
    scope = {"org": org, "namespace": team}
    callers = {
        "alice": (person(org, [team, source], "alice"), {"tags_all": ["alice"]}, True),
        "bob": (person(org, [team, source], "bob"), {"key_prefix": "bob/"}, False),
    }
    for n in range(8):
        rule_id, start = f"shared-{n}", Barrier(len(callers))

        def save(who: str, rule_id: str = rule_id, start: Barrier = start) -> httpx.Response:
            token, conditions, enabled = callers[who]
            body = {"rule_id": rule_id, "from_namespace": source, "conditions": conditions}
            start.wait(timeout=30)
            return post(
                control_plane_url,
                token,
                "memory.copy_rule.set",
                {**scope, **body, "enabled": enabled},
            )

        with ThreadPoolExecutor(max_workers=len(callers)) as pool:
            answers = dict(zip(callers, pool.map(save, callers), strict=True))
        statuses = {who: r.status_code for who, r in answers.items()}
        winners = [who for who, status in statuses.items() if status == 200]
        assert len(winners) == 1, f"round {n}: {statuses}"
        [winner] = winners
        loser = next(who for who in callers if who != winner)
        assert statuses[loser] in (403, 503), f"round {n}: {answers[loser].text}"
        listed = ok(
            control_plane_url,
            callers[loser][0],
            "memory.copy_rule.list",
            {**scope, "rule_id": rule_id},
        )
        [live] = listed["rules"]
        _, conditions, enabled = callers[winner]
        assert (live["owner"], live["revision"], live["conditions"], live["enabled"]) == (
            winner,
            1,
            conditions,
            enabled,
        ), f"round {n}: {live}"
        assert live == answers[winner].json()["rule"]
        versions = ch_client.query(
            "SELECT count() FROM loom.memory_copy_rules WHERE org = {org:String} "
            "AND namespace = {ns:String} AND rule_id = {rule:String}",
            parameters={"org": org, "ns": team, "rule": rule_id},
        ).result_rows
        assert versions == [(1,)], f"round {n}: the refused save wrote a row"


# A copy rule's schedule: its owner's consent that the rule runs unattended at one
# revision.

_SCHEDULE = ("schedule_hours", "schedule_revision", "schedule_consented_at")
_NONE = (0, 0, None)


class _Rule:
    """A fresh org with a destination and a source, `alice` whose token writes both, and
    her rule `runbooks`, saved enabled at revision 1 with no schedule.

    With `granted` she also holds the grants a consent needs (`grant_owner`). With
    `handle` she signs in by an email the directory ties to that login handle, and the
    grants are stored under the handle. `restricted` names the namespace ("source" or
    "team") that is restricted, with her direct grant on it."""

    def __init__(
        self, base: str, ch: Any, *, granted: bool = False, handle: str = "", restricted: str = ""
    ) -> None:
        self.base, self.ch, tag = base, ch, uuid.uuid4().hex[:6]
        self.org = unique_org("copy-schedule")
        self.team, self.source = f"team-{tag}", f"notes-{tag}"
        self.owner = f"{handle}@copy-rules.example" if handle else "alice"
        self.alice = person(self.org, [self.team, self.source], self.owner)
        # The rows below are stored before the org's first call: a server keeps an org's
        # restricted set and a subject's spellings for a while.
        now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
        directory = {"active": True, "kind": "memory", "created_at": now, "updated_at": now}
        if handle:
            needs_sign_in(base)
            # An account with no password: its email is verified.
            account = {"owner_email": handle, "contact_email": self.owner, **directory}
            _insert(ch, "loom.namespaces", {"org": self.org, "namespace": handle, **account})
        if restricted:
            needs_sign_in(base)
            name = {"source": self.source, "team": self.team}[restricted]
            scope = {"org": self.org, "namespace": name}
            row = {**scope, "owner_email": "boss", "classification": "restricted", **directory}
            _insert(ch, "loom.namespaces", row)
            grant = {"subject": self.owner, "role": "writer", "granted_at": now}
            _insert(
                ch,
                "loom.namespace_grants",
                {**scope, **grant, "granted_by": "boss", "version": time.time_ns()},
            )
        if granted:
            grant_owner(base, self.org, handle or self.owner, self.source, self.team)
        self.scope = {"org": self.org, "namespace": self.team}
        self.body = {
            **self.scope,
            "rule_id": "runbooks",
            "from_namespace": self.source,
            "conditions": {"key_prefix": "runbook/"},
            "enabled": True,
        }
        first = self.saved()
        assert (first["revised"], first["rule"]["revision"]) == (True, 1)
        assert first["rule"]["schedule"] is None and self.schedule() == _NONE

    def save(self, token: str | None = None, **over: Any) -> httpx.Response:
        return post(self.base, token or self.alice, "memory.copy_rule.set", {**self.body, **over})

    def saved(self, **over: Any) -> dict[str, Any]:
        r = self.save(**over)
        assert r.status_code == 200, r.text
        return dict(r.json())

    def consented(self, hours: int = 24, revision: int = 1) -> dict[str, Any]:
        """The schedule the rule lists after a consent to `revision`."""
        saved = self.saved(schedule_hours=hours, schedule_revision=revision)
        assert saved["revised"] is False
        return dict(saved["rule"]["schedule"])

    def stored(self) -> dict[str, Any]:
        """The rule's newest row, whole. Each save that writes stores a higher
        `version`, so two equal reads are a save that wrote nothing."""
        return _stored(self.ch, self.org, self.team, "runbooks")

    def schedule(self) -> tuple[Any, ...]:
        """The three stored schedule columns."""
        row = self.stored()
        return tuple(row[name] for name in _SCHEDULE)

    def listed(self, token: str | None = None) -> dict[str, Any]:
        ask = {**self.scope, "rule_id": "runbooks"}
        [rule] = ok(self.base, token or self.alice, "memory.copy_rule.list", ask)["rules"]
        return dict(rule)

    def refused(self, r: httpx.Response, status: int, code: str) -> str:
        """`r` is the refusal named and the rule's rows are the ones stored before it;
        the refusal's message."""
        assert (r.status_code, r.json()["detail"]["code"]) == (status, code), r.text
        return str(r.json()["detail"]["message"])


def test_a_consent_on_an_unchanged_rule_is_stored_and_listed_live(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client, granted=True)
    before = rule.stored()
    saved = rule.saved(schedule_hours=24, schedule_revision=1)
    # The conditions did not change, so no revision was stored: the consent was.
    assert saved["revised"] is False
    schedule = saved["rule"]["schedule"]
    assert {k: v for k, v in schedule.items() if k != "consented_at"} == {
        "every_hours": 24,
        "revision": 1,
        "live": True,
    }
    row = rule.stored()
    assert {k: row[k] for k in row if k not in ("updated_at", "version", *_SCHEDULE[2:])} == {
        "org": rule.org,
        "namespace": rule.team,
        "rule_id": "runbooks",
        "revision": 1,
        "owner": "alice",
        "enabled": True,
        "from_namespace": rule.source,
        "conditions": '{"key_prefix":"runbook/"}',
        "created_at": before["created_at"],
        "tombstoned_at": None,
        "schedule_hours": 24,
        "schedule_revision": 1,
    }
    # The consent's time is the save's.
    assert row["schedule_consented_at"] == row["updated_at"] > before["updated_at"]
    assert row["version"] > before["version"]
    # A viewer of the destination lists it with its schedule, due at the consent, and the
    # source unnamed, since it does not read the source.
    reader = mint_test_token(
        org=rule.org, namespaces=[rule.team], roles=["viewer"], subject="sa:reader"
    )
    listed = {**saved["rule"], "next_due": schedule["consented_at"]}
    assert listed == rule.listed()
    assert rule.listed(reader) == {**listed, "from_namespace": ""}


def test_the_same_consent_sent_twice_writes_one_row_and_keeps_consented_at(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client, granted=True)
    first = rule.saved(schedule_hours=24, schedule_revision=1)
    stored = rule.stored()
    again = rule.saved(schedule_hours=24, schedule_revision=1)
    assert again == first
    assert rule.stored() == stored
    # Another interval is another consent, with its own time.
    assert rule.consented(hours=48)["every_hours"] == 48
    longer = rule.stored()
    assert longer["version"] > stored["version"]
    assert longer["schedule_consented_at"] > stored["schedule_consented_at"]


def test_a_schedule_for_another_revision_is_refused(control_plane_url: str, ch_client: Any) -> None:
    rule = _Rule(control_plane_url, ch_client)
    stored = rule.stored()
    for revision in (2, 7):
        message = rule.refused(
            rule.save(schedule_hours=24, schedule_revision=revision), 409, "PRECONDITION_FAILED"
        )
        assert message == "the rule is at revision 1: preview that revision and consent to it"
    # A body without the revision, or with a revision and no interval, is refused whole.
    for fields in ({"schedule_hours": 24}, {"schedule_revision": 1}, {"schedule_hours": 721}):
        rule.refused(rule.save(**fields), 422, "VALIDATION_FAILED")
    assert rule.stored() == stored


def test_a_save_that_changes_the_conditions_cannot_carry_a_consent(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    stored = rule.stored()
    # The body names the revision its own change would create.
    r = rule.save(conditions={"pinned": True}, schedule_hours=24, schedule_revision=2)
    message = rule.refused(r, 409, "PRECONDITION_FAILED")
    assert message == (
        "revision 2 is not stored: save the rule without a schedule, "
        "preview revision 2, then consent to it"
    )
    assert rule.stored() == stored
    assert rule.listed()["conditions"] == {"key_prefix": "runbook/"}
    # So is the first save of a rule.
    r = rule.save(rule_id="another", schedule_hours=24, schedule_revision=1)
    assert "revision 1 is not stored" in rule.refused(r, 409, "PRECONDITION_FAILED")
    listed = ok(control_plane_url, rule.alice, "memory.copy_rule.list", rule.scope)["rules"]
    assert [r["rule_id"] for r in listed] == ["runbooks"]


def test_changing_the_conditions_turns_the_schedule_off(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client, granted=True)
    assert rule.consented()["live"] is True
    assert rule.listed()["schedule"]["live"] is True and rule.schedule()[:2] == (24, 1)
    changed = rule.saved(conditions={"pinned": True})
    assert (changed["revised"], changed["rule"]["revision"]) == (True, 2)
    assert changed["rule"]["schedule"] is None and rule.listed()["schedule"] is None
    assert rule.schedule() == _NONE
    # The consent to revision 1 does not return with its conditions: they are revision 3.
    back = rule.saved()
    assert (back["rule"]["revision"], back["rule"]["schedule"], rule.schedule()) == (3, None, _NONE)


def test_a_pause_and_resume_keep_the_schedule(control_plane_url: str, ch_client: Any) -> None:
    rule = _Rule(control_plane_url, ch_client, granted=True)
    schedule = rule.consented()
    consented_at = rule.stored()["schedule_consented_at"]
    # Both saves leave the schedule out, as a client that knows no schedule does.
    paused = rule.saved(enabled=False)
    assert paused["rule"]["schedule"] == {**schedule, "live": False}
    assert rule.schedule() == (24, 1, consented_at)
    resumed = rule.saved()
    assert resumed["rule"]["schedule"] == schedule == rule.listed()["schedule"]
    assert rule.schedule() == (24, 1, consented_at)
    assert rule.stored()["enabled"] is True


def test_schedule_hours_zero_turns_it_off(control_plane_url: str, ch_client: Any) -> None:
    rule = _Rule(control_plane_url, ch_client, granted=True)
    rule.consented()
    off = rule.saved(schedule_hours=0)
    assert (off["revised"], off["rule"]["revision"], off["rule"]["schedule"]) == (False, 1, None)
    assert rule.schedule() == _NONE and rule.listed()["schedule"] is None
    # With no schedule stored, turning it off again writes nothing.
    stored = rule.stored()
    rule.saved(schedule_hours=0)
    assert rule.stored() == stored


def test_a_delete_clears_the_schedule_and_a_rule_saved_again_has_none(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client, granted=True)
    rule.consented()
    by_id = {**rule.scope, "rule_id": "runbooks"}
    assert ok(control_plane_url, rule.alice, "memory.copy_rule.delete", by_id)["deleted"]
    tombstone = rule.stored()
    assert tombstone["tombstoned_at"] is not None and tombstone["revision"] == 1
    assert rule.schedule() == _NONE
    anew = rule.saved()
    assert (anew["revised"], anew["rule"]["revision"], anew["rule"]["schedule"]) == (True, 2, None)
    assert rule.schedule() == _NONE


def test_a_row_written_without_the_columns_reads_as_no_schedule(
    control_plane_url: str, ch_client: Any
) -> None:
    """A build one release behind writes a rule's whole row with its own column list.
    Its pause over a scheduled rule stores the columns' defaults: no schedule."""
    rule = _Rule(control_plane_url, ch_client, granted=True)
    rule.consented()
    row = rule.stored()
    earlier = [name for name in row if name not in _SCHEDULE]
    ch_client.insert(
        "loom.memory_copy_rules",
        [[{**row, "enabled": False, "version": row["version"] + 1}[name] for name in earlier]],
        column_names=earlier,
    )
    assert rule.schedule() == _NONE
    listed = rule.listed()
    assert (listed["enabled"], listed["schedule"]) == (False, None)
    # Enabling the rule again does not bring the schedule back.
    assert rule.saved()["rule"]["schedule"] is None and rule.schedule() == _NONE


def test_a_service_account_cannot_consent(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    stored = rule.stored()
    robot = mint_test_token(
        org=rule.org, namespaces=[rule.team, rule.source], roles=["admin"], subject="sa:bot"
    )
    r = rule.save(robot, schedule_hours=24, schedule_revision=1)
    assert rule.refused(r, 403, "AUTH_INSUFFICIENT") == "a person saves a copy rule"
    # Nor does another person: the consent is the owner's.
    bob = person(rule.org, [rule.team, rule.source], "bob")
    r = rule.save(bob, schedule_hours=24, schedule_revision=1)
    assert rule.refused(r, 403, "AUTH_INSUFFICIENT") == "another person owns this copy rule"
    assert rule.stored() == stored


def test_the_list_names_what_executes_the_rule(control_plane_url: str, ch_client: Any) -> None:
    rule = _Rule(control_plane_url, ch_client)
    assert rule.listed()["executed_as"] == "copy_rule:runbooks@1"
    changed = rule.saved(conditions={"pinned": True})
    assert changed["rule"]["executed_as"] == "copy_rule:runbooks@2" == rule.listed()["executed_as"]


async def test_a_conditions_change_and_a_consent_sent_at_once_never_leave_a_live_schedule_at_an_unseen_revision(
    control_plane_url: str, ch_client: Any
) -> None:
    """Twenty rounds of two saves of one rule sent together: one changes the conditions,
    the other consents to the revision the rule was at, with the conditions it had. The
    saves are ordered by the namespace's claim. Whichever lands first, the rule ends at
    the new revision with no schedule: the consent named the revision before it."""
    rule = _Rule(control_plane_url, ch_client, granted=True)
    headers = {"Authorization": f"Bearer {rule.alice}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60.0) as c:

        async def save(body: dict[str, Any]) -> httpx.Response:
            return await past_rate_limit(
                lambda: c.post("/v1/memory.copy_rule.set", json=body, headers=headers)
            )

        was = rule.body
        for n in range(20):
            revision = n + 1
            change = {**rule.body, "conditions": {"key_prefix": f"round-{n}/"}}
            consent = {**was, "schedule_hours": 24, "schedule_revision": revision}
            changed, consented = await asyncio.gather(save(change), save(consent))
            # A save that did not get the claim in time is sent again, alone.
            if changed.status_code == 503:
                changed = await save(change)
            assert changed.status_code == 200, f"round {n}: {changed.text}"
            assert consented.status_code in (200, 409, 503), f"round {n}: {consented.text}"
            if consented.status_code == 200:
                # It landed first, on the revision it named.
                answer = consented.json()["rule"]
                assert (answer["revision"], answer["schedule"]["revision"]) == (revision, revision)
            row = rule.stored()
            assert row["revision"] == revision + 1, f"round {n}: {row}"
            assert rule.schedule() == _NONE, f"round {n}: a schedule at an unseen revision"
            assert rule.listed()["schedule"] is None
            was = change


# The owner's standing: a consent is stored only while the rule's owner reaches both
# namespaces through grants, with no token.


def test_a_consent_by_an_owner_with_grants_is_stored(
    control_plane_url: str, ch_client: Any
) -> None:
    """A viewer grant on the source and a writer grant on the destination are enough."""
    rule = _Rule(control_plane_url, ch_client, granted=True)
    before = rule.stored()
    schedule = rule.consented()
    assert schedule["live"] is True and rule.schedule()[:2] == (24, 1)
    assert rule.stored()["schedule_consented_at"] > before["updated_at"]


def test_a_consent_by_an_owner_whose_grant_is_under_another_spelling_is_stored(
    control_plane_url: str, ch_client: Any
) -> None:
    """The owner signs in by her verified email and her grants are stored under her
    login handle. A grant read by the token's spelling alone would find none."""
    handle = f"alice-{uuid.uuid4().hex[:6]}"
    rule = _Rule(control_plane_url, ch_client, granted=True, handle=handle)
    # Of her two spellings only the handle holds a grant row.
    subjects = ch_client.query(
        "SELECT DISTINCT subject FROM loom.namespace_grants FINAL "
        "WHERE org = {org:String} AND subject IN {hers:Array(String)}",
        parameters={"org": rule.org, "hers": [handle, rule.owner]},
    ).result_rows
    assert subjects == [(handle,)]
    assert rule.consented()["live"] is True
    assert rule.stored()["owner"] == rule.owner != handle and rule.schedule()[:2] == (24, 1)


def test_a_consent_by_an_owner_whose_access_is_a_token_claim_is_refused_with_the_reason(
    control_plane_url: str, ch_client: Any
) -> None:
    needs_sign_in(control_plane_url)
    rule = _Rule(control_plane_url, ch_client)
    stored = rule.stored()
    r = rule.save(schedule_hours=24, schedule_revision=1)
    message = rule.refused(r, 403, "AUTH_INSUFFICIENT")
    assert r.json()["detail"]["reason"] == "owner_lost_access"
    assert message == (
        "a scheduled run reads with the grants of its owner: 'alice' needs a viewer grant on "
        f"'{rule.org}/{rule.source}' and a writer grant on '{rule.org}/{rule.team}'; access "
        "from the claims of a token or a role is not enough"
    )
    assert rule.stored() == stored and rule.listed()["schedule"] is None


def test_a_consent_where_sign_in_is_off_is_refused_with_no_retry_time(
    control_plane_url: str, ch_client: Any
) -> None:
    """Nothing vouches for the owner there, whatever her token says, and no retry
    changes it: the refusal is the caller's and carries no retry time."""
    with httpx.Client(base_url=control_plane_url, timeout=30.0) as c:
        if c.post("/v1/memory.copy_rule.list", json={}).status_code == 401:
            pytest.skip("needs a server with sign-in off (LOOM_AUTH_REQUIRED=false)")
    rule = _Rule(control_plane_url, ch_client)
    stored = rule.stored()
    r = rule.save(schedule_hours=24, schedule_revision=1)
    message = rule.refused(r, 409, "PRECONDITION_FAILED")
    assert message == (
        "a schedule needs a deployment that requires sign-in: nothing vouches for its owner here"
    )
    detail = r.json()["detail"]
    assert (detail["reason"], detail["retryable"]) == ("unverified", False)
    assert "retry_after_s" not in detail and "retry-after" not in r.headers
    assert rule.stored() == stored and rule.listed()["schedule"] is None
    # A save that stores no consent still lands there.
    assert rule.saved(enabled=False)["rule"]["enabled"] is False


def _restricted_is_refused(base: str, ch_client: Any, restricted: str) -> None:
    rule = _Rule(base, ch_client, restricted=restricted)
    stored = rule.stored()
    r = rule.save(schedule_hours=24, schedule_revision=1)
    message = rule.refused(r, 422, "VALIDATION_FAILED")
    assert message == "a scheduled run never reads a restricted namespace"
    assert r.json()["detail"]["reason"] == "restricted"
    assert rule.stored() == stored and rule.listed()["schedule"] is None


def test_a_consent_for_a_restricted_source_is_refused(
    control_plane_url: str, ch_client: Any
) -> None:
    _restricted_is_refused(control_plane_url, ch_client, "source")


def test_a_consent_for_a_restricted_destination_is_refused(
    control_plane_url: str, ch_client: Any
) -> None:
    _restricted_is_refused(control_plane_url, ch_client, "team")


def test_a_consent_by_a_revoked_owner_is_refused(control_plane_url: str, ch_client: Any) -> None:
    """The owner's login handle is revoked while the token of her verified email still
    verifies: a revocation under either spelling ends her standing."""
    handle = f"alice-{uuid.uuid4().hex[:6]}"
    rule = _Rule(control_plane_url, ch_client, granted=True, handle=handle)
    stored = rule.stored()
    # The handle is this test's own, and the row lapses by itself.
    lapses = datetime.now(UTC) + timedelta(minutes=10)
    _insert(
        ch_client, "loom.revoked_tokens", {"jti": handle, "expires_at": lapses, "revoked_by": "it"}
    )
    r = rule.save(schedule_hours=24, schedule_revision=1)
    message = rule.refused(r, 403, "AUTH_INSUFFICIENT")
    assert message == (
        "the owner's sign-in is revoked or deactivated: a schedule cannot be consented to"
    )
    assert r.json()["detail"]["reason"] == "owner_revoked"
    assert rule.stored() == stored and rule.listed()["schedule"] is None


def test_a_pause_by_an_owner_without_grants_still_works(
    control_plane_url: str, ch_client: Any
) -> None:
    """A save that names no schedule stores no consent and makes no check: an owner
    whose access is a token's claim pauses, resumes, turns off and deletes her rule."""
    needs_sign_in(control_plane_url)
    rule = _Rule(control_plane_url, ch_client)
    # The rule holds a schedule, stored as a consent would store it.
    row = rule.stored()
    consented = {
        "schedule_hours": 24,
        "schedule_revision": 1,
        "schedule_consented_at": row["updated_at"],
    }
    _insert(
        ch_client, "loom.memory_copy_rules", {**row, **consented, "version": row["version"] + 1}
    )
    schedule = rule.listed()["schedule"]
    assert (schedule["every_hours"], schedule["live"]) == (24, True)
    # The sentinel: the check, when a save makes it, refuses this owner.
    r = rule.save(schedule_hours=48, schedule_revision=1)
    rule.refused(r, 403, "AUTH_INSUFFICIENT")
    assert r.json()["detail"]["reason"] == "owner_lost_access"
    paused = rule.saved(enabled=False)
    assert paused["rule"]["schedule"] == {**schedule, "live": False}
    assert rule.saved()["rule"]["schedule"] == schedule
    # The same consent sent again stores none either.
    assert rule.saved(schedule_hours=24, schedule_revision=1)["rule"]["schedule"] == schedule
    assert rule.saved(schedule_hours=0)["rule"]["schedule"] is None
    by_id = {**rule.scope, "rule_id": "runbooks"}
    assert ok(control_plane_url, rule.alice, "memory.copy_rule.delete", by_id)["deleted"]


# A rule's last unattended run: one row a rule id in `loom.memory_copy_rule_runs`. No
# op writes the table, so a test stores the row the way a run would.

_RUNS = "loom.memory_copy_rule_runs"
_RUN = (
    "SELECT * FROM loom.memory_copy_rule_runs FINAL "
    "WHERE org = {org:String} AND namespace = {ns:String} AND rule_id = {rule:String}"
)


def utc(at: Any) -> datetime:
    """A time the server answered or ClickHouse returned, as an aware UTC time."""
    at = datetime.fromisoformat(at) if isinstance(at, str) else at
    return at if at.tzinfo else at.replace(tzinfo=UTC)


def store_runs(ch_client: Any, rows: list[dict[str, Any]]) -> None:
    from server.memory.store.copy_rule_runs import _COLUMNS

    columns = _COLUMNS.split(", ")
    ch_client.insert(_RUNS, [[row[name] for name in columns] for row in rows], column_names=columns)


def run_of(
    org: str, namespace: str, rule_id: str, from_namespace: str, started_at: datetime, **over: Any
) -> dict[str, Any]:
    """A whole run row of the rule, as the store builds it: refused two seconds after
    it started, because the source is restricted."""
    from server.memory.store.copy_rule_runs import run_row

    columns: dict[str, Any] = {
        "org": org,
        "namespace": namespace,
        "rule_id": rule_id,
        "from_namespace": from_namespace,
        "revision": 1,
        "trigger": "schedule",
        "started_at": started_at,
        "finished_at": started_at + timedelta(seconds=2),
        "outcome": "refused",
        "reason": "restricted",
        "applied": 0,
        "failed": 0,
        "pending": 3,
        "version": 1,
    }
    return run_row(**{**columns, **over})


def _ran(rule: _Rule, **over: Any) -> dict[str, Any]:
    """A run of `rule` stored as its last, started right after the rule was saved."""
    started = utc(rule.listed()["created_at"]) + timedelta(milliseconds=1)
    row = run_of(rule.org, rule.team, "runbooks", rule.source, started, **over)
    store_runs(rule.ch, [row])
    return row


def _last_run(answer: dict[str, Any]) -> dict[str, Any]:
    """A listed rule's `last_run` with its two times as aware UTC times."""
    last = dict(answer["last_run"])
    return {**last, "started_at": utc(last["started_at"]), "finished_at": utc(last["finished_at"])}


def test_the_list_shows_a_stored_run_and_the_next_due(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client, granted=True)
    never = rule.listed()
    assert (never["last_run"], never["next_due"]) == (None, None)
    schedule = rule.consented(hours=24)
    # Scheduled and never run: due at the consent.
    never = rule.listed()
    assert (never["last_run"], never["next_due"]) == (None, schedule["consented_at"])
    row = _ran(rule, trigger="request", outcome="ran", reason="", applied=3, failed=1, pending=7)
    listed = rule.listed()
    assert _last_run(listed) == {
        "revision": 1,
        "trigger": "request",
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "outcome": "ran",
        "reason": "",
        "applied": 3,
        "failed": 1,
        "pending": 7,
    }
    assert utc(listed["next_due"]) == row["started_at"] + timedelta(hours=24)
    # Every column of the row is the one built.
    [stored] = ch_client.query(
        _RUN, parameters={"org": rule.org, "ns": rule.team, "rule": "runbooks"}
    ).named_results()
    times = ("started_at", "finished_at")
    assert {**stored, **{name: utc(stored[name]) for name in times}} == row
    # The rule's next run replaces the row: a failed one is due an hour after its start.
    later = row["started_at"] + timedelta(hours=24)
    store_runs(
        ch_client,
        [
            {**row, "started_at": later, "finished_at": later, "version": 2}
            | {"outcome": "failed", "reason": "error", "applied": 0, "failed": 0}
        ],
    )
    listed = rule.listed()
    assert (listed["last_run"]["outcome"], listed["last_run"]["reason"]) == ("failed", "error")
    assert utc(listed["next_due"]) == later + timedelta(hours=1)
    # A paused rule keeps its last run and is not due.
    rule.saved(enabled=False)
    paused = rule.listed()
    assert (paused["next_due"], paused["last_run"]) == (None, listed["last_run"])


def test_a_destination_viewer_without_the_source_reads_no_reason(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    row = _ran(rule)
    reader = mint_test_token(
        org=rule.org, namespaces=[rule.team], roles=["viewer"], subject="sa:reader"
    )
    # The sentinel: the stored reason is one the owner is served.
    assert rule.listed()["last_run"]["reason"] == "restricted"
    assert _last_run(rule.listed(reader)) == {
        "revision": 1,
        "trigger": "schedule",
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
        "outcome": "refused",
        "reason": None,
        "applied": 0,
        "failed": 0,
        "pending": 3,
    }
    # Nor does an administrator of the destination who cannot read the source.
    admin = person(rule.org, [rule.team], "carol", role="admin")
    assert rule.listed(admin)["last_run"]["reason"] is None


def test_the_owner_and_a_reader_of_the_source_read_the_reason(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client)
    _ran(rule)
    bob = person(rule.org, [rule.team, rule.source], "bob", role="viewer")
    robot = mint_test_token(
        org=rule.org, namespaces=[rule.team, rule.source], roles=["viewer"], subject="sa:reader"
    )
    for token in (rule.alice, bob, robot):
        assert rule.listed(token)["last_run"]["reason"] == "restricted"
    # The owner reads it without a grant on the source left.
    alone = person(rule.org, [rule.team], "alice", role="viewer")
    assert rule.listed(alone)["last_run"]["reason"] == "restricted"


def test_a_rule_deleted_and_saved_again_lists_no_last_run(
    control_plane_url: str, ch_client: Any
) -> None:
    rule = _Rule(control_plane_url, ch_client, granted=True)
    rule.consented()
    _ran(rule)
    assert rule.listed()["last_run"]["outcome"] == "refused"
    by_id = {**rule.scope, "rule_id": "runbooks"}
    assert ok(control_plane_url, rule.alice, "memory.copy_rule.delete", by_id)["deleted"]

    def stored() -> list[Any]:
        return list(
            ch_client.query(
                "SELECT rule_id, outcome FROM loom.memory_copy_rule_runs FINAL "
                "WHERE org = {org:String}",
                parameters={"org": rule.org},
            ).result_rows
        )

    # The delete removed no run row, and the id saved again does not list the old run.
    assert stored() == [("runbooks", "refused")]
    assert rule.saved()["rule"]["revision"] == 2
    anew = rule.listed()
    assert (anew["last_run"], anew["next_due"]) == (None, None)
    schedule = rule.consented(revision=2)
    due = rule.listed()
    assert (due["last_run"], due["next_due"]) == (None, schedule["consented_at"])
    assert stored() == [("runbooks", "refused")]


def test_run_rows_of_deleted_rules_do_not_hide_a_live_rules_run(
    control_plane_url: str, ch_client: Any
) -> None:
    """The namespace holds the run rows of 101 rule ids no live rule holds, each sorted
    before the live rule's id. A read cut by the namespace at 101 rows would not reach
    the live rule's row."""
    rule = _Rule(control_plane_url, ch_client)
    started = utc(rule.listed()["created_at"]) + timedelta(milliseconds=1)
    dead = [
        run_of(rule.org, rule.team, f"a-dead-{n:03d}", rule.source, started, reason="rule_too_wide")
        for n in range(101)
    ]
    live = run_of(rule.org, rule.team, "runbooks", rule.source, started)
    store_runs(ch_client, [*dead, live])
    [count] = ch_client.query(
        "SELECT count() FROM loom.memory_copy_rule_runs FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": rule.org, "ns": rule.team},
    ).result_rows
    assert count == (102,)
    for listed in (
        rule.listed(),
        ok(control_plane_url, rule.alice, "memory.copy_rule.list", rule.scope)["rules"][0],
    ):
        assert (listed["rule_id"], listed["last_run"]["reason"]) == ("runbooks", "restricted")


async def test_the_store_replaces_a_rules_run_row_and_reads_it_back(
    control_plane_url: str,
) -> None:
    """`insert`, `next_run_version`, `find` and `for_namespace` on the table: a rule's
    second run replaces its first, and a read answers the rows of the ids it names."""
    from server.core.ch import get_client
    from server.memory.store import copy_rule_runs as store

    org, tag = unique_org("copy-rule-runs"), uuid.uuid4().hex[:6]
    team, source = f"team-{tag}", f"notes-{tag}"
    started = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    ch = get_client()
    await ch.connect()
    try:
        assert await store.find(org, team, "runbooks") is None
        assert await store.for_namespace(org, team, ["runbooks", "other"]) == []
        first = await store.next_run_version(org, team, "runbooks")
        row = run_of(org, team, "runbooks", source, started, version=first, pending=25)
        await store.insert(row)
        assert await store.find(org, team, "runbooks") == row
        version = await store.next_run_version(org, team, "runbooks")
        assert version > first
        later = started + timedelta(hours=1)
        second = run_of(
            org, team, "runbooks", source, later, version=version, outcome="ran", reason=""
        )
        await store.insert(second)
        other = run_of(org, team, "other", source, started, version=first)
        await store.insert(other)
        assert await store.find(org, team, "runbooks") == second
        assert await store.find(org, f"elsewhere-{tag}", "runbooks") is None
        listed = await store.for_namespace(org, team, ["runbooks", "absent"])
        assert listed == [second]
        both = await store.for_namespace(org, team, ["other", "runbooks"])
        assert sorted(both, key=lambda r: r["rule_id"]) == [other, second]
    finally:
        await ch.disconnect()
