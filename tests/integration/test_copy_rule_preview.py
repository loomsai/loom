"""`memory.copy_rule.run` against a running server and real rows: a preview names what
each selected memory would do, writes nothing, and is refused to a caller who cannot
read the rule's source.

Skips without LOOM_BASE_URL (tests/integration/conftest.py).
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))

from tests.integration._eventually import (  # noqa: E402
    acl_change_adopted,
    overrides_adopted_sync,
    wait_until,
)
from tests.integration._resources import unique_org  # noqa: E402

# A latency reading (`budget_violation`) is the transport's row for any slow call, not
# something an op writes.
_COUNTS = {
    "memory": "SELECT count() FROM loom.memory WHERE org = {org:String}",
    "refusals": "SELECT count() FROM loom.memory_refusals WHERE org = {org:String}",
    "events": (
        "SELECT count() FROM loom.events WHERE org = {org:String} AND kind != 'budget_violation'"
    ),
}
_AUDIT = (
    "SELECT namespace, subject FROM loom.audit_log "
    "WHERE org = {org:String} AND event_type = 'memory.copy_rule.run'"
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


def _counts(ch_client: Any, org: str) -> dict[str, int]:
    return {
        name: int(ch_client.query(sql, parameters={"org": org}).result_rows[0][0])
        for name, sql in _COUNTS.items()
    }


class _Pair:
    """A destination and a source namespace of one fresh org, a person who writes both,
    and a rule that selects the source's memories tagged `share`."""

    def __init__(self, base: str) -> None:
        self.base, tag = base, uuid.uuid4().hex[:6]
        self.org = unique_org("copy-preview")
        self.team, self.source = f"team-{tag}", f"notes-{tag}"
        self.alice = person(self.org, [self.team, self.source], "alice")
        self.scope = {"org": self.org, "namespace": self.team}
        self.conditions = {"tags_all": ["share"]}

    def write(self, key: str, value: str, **over: Any) -> dict[str, Any]:
        """A memory tagged `share` in the source, under the agent `w`."""
        body = {
            "org": self.org,
            "namespace": self.source,
            "agent": "w",
            "memory_key": key,
            "value": value,
            "tags": ["share"],
        }
        return ok(self.base, self.alice, "memory.set", {**body, **over})

    def save_rule(self) -> None:
        rule = {"rule_id": "shared", "from_namespace": self.source, "conditions": self.conditions}
        ok(self.base, self.alice, "memory.copy_rule.set", {**self.scope, **rule})

    def copy(self, key: str) -> str:
        """Copy the source's `key` into the destination by hand; the copy's id."""
        body = {
            "from_org": self.org,
            "from_namespace": self.source,
            "memory_key": key,
            "to_namespace": self.team,
        }
        return str(ok(self.base, self.alice, "memory.copy_to", body)["target_memory_id"])

    def run(self, token: str | None = None, **over: Any) -> httpx.Response:
        body = {**self.scope, "rule_id": "shared", **over}
        return post(self.base, token or self.alice, "memory.copy_rule.run", body)


def test_a_preview_names_each_outcome(control_plane_url: str) -> None:
    """Real rows for a new match, a hand copy already there, a hand copy since deleted,
    an edited source and a key another row holds."""
    pair = _Pair(control_plane_url)
    texts = {
        "share/new": "the staging cluster drains before a deploy",
        "share/copied": "invoices close on the last business day",
        "share/removed": "the legacy importer runs every sunday night",
        "share/edited": "support rotates on mondays",
        "share/taken": "the office wifi password changes each quarter",
    }
    ids = {key: str(pair.write(key, text)["memory_id"]) for key, text in texts.items()}
    pair.write("other/untagged", "this memory carries no tag the rule names", tags=[])
    pair.save_rule()
    copies = {key: pair.copy(key) for key in ("share/copied", "share/removed", "share/edited")}
    at_copy = {"agent": "-", "memory_key": "share/removed"}
    assert ok(control_plane_url, pair.alice, "memory.delete", {**pair.scope, **at_copy})[
        "tombstoned"
    ]
    edited = pair.write("share/edited", "support rotates on tuesdays")
    assert str(edited["memory_id"]) == ids["share/edited"]
    taken = {"agent": "planner", "memory_key": "share/taken", "value": "a note of the planner's"}
    ok(control_plane_url, pair.alice, "memory.set", {**pair.scope, **taken})

    r = pair.run()
    assert r.status_code == 200, r.text
    out = r.json()
    rows = {row["memory_key"]: row for row in out.pop("rows")}
    assert out == {
        "rule_id": "shared",
        "revision": 1,
        "from_namespace": pair.source,
        "conditions_sha256": hashlib.sha256(b'{"tags_all":["share"]}').hexdigest(),
        "matched": 5,
        "would_apply": 1,
        "noop": 1,
        "refused": 2,
        "already_copied": 1,
        "truncated": False,
        "reasons": {"diverged": 1, "removed": 1, "collision": 1},
        "dry_run": True,
        "applied": 0,
        "failed": 0,
        "pending": 0,
        "source_counts": "served",
        "outcome": None,
        "reason": None,
    }
    # The copy already there is counted and not listed; the rest are in key order.
    assert list(rows) == ["share/edited", "share/new", "share/removed", "share/taken"]
    assert {key: (row["status"], row["reason"]) for key, row in rows.items()} == {
        "share/edited": ("noop", "diverged"),
        "share/new": ("would_apply", ""),
        "share/removed": ("refused", "removed"),
        "share/taken": ("refused", "collision"),
    }
    for key, row in rows.items():
        assert (row["agent"], row["session_id"], row["memory_id"]) == ("w", "-", ids[key])
        assert row["target_memory_id"] == copies.get(key, "")
        assert len(row["content_sha256"]) == 64
    # No memory text is in the answer.
    for text in (*texts.values(), "tuesdays", "planner's"):
        assert text not in r.text


def test_a_preview_writes_no_memory_row_refusal_or_event(
    control_plane_url: str, ch_client: Any
) -> None:
    """The row counts of `loom.memory`, `loom.memory_refusals` and `loom.events` after a
    preview and one sentinel write are the counts before plus the sentinel's one memory
    row, so a store that had dropped every write could not pass."""
    pair = _Pair(control_plane_url)
    pair.write("share/first", "the build cache is cleared on fridays")
    pair.write("share/second", "the pager escalates after ten minutes")
    pair.copy("share/second")
    pair.save_rule()
    before = _counts(ch_client, pair.org)
    assert before["memory"] == 3

    r = pair.run()
    assert r.status_code == 200, r.text
    answer = r.json()
    assert (answer["matched"], answer["would_apply"], answer["already_copied"]) == (2, 1, 1)

    sentinel = {"agent": "w", "memory_key": "sentinel", "value": "written after the preview"}
    ok(control_plane_url, pair.alice, "memory.set", {**pair.scope, **sentinel})
    wait_until(
        lambda: _counts(ch_client, pair.org)["memory"] > before["memory"],
        description="the sentinel row",
    )
    assert _counts(ch_client, pair.org) == {**before, "memory": before["memory"] + 1}

    # One audit row in the destination: the counts, and no key, id or hash of a memory.
    wait_until(
        lambda: len(ch_client.query(_AUDIT, parameters={"org": pair.org}).result_rows) >= 1,
        description="the audit row",
    )
    [(namespace, subject)] = ch_client.query(_AUDIT, parameters={"org": pair.org}).result_rows
    assert namespace == pair.team
    assert json.loads(subject) == {
        "rule_id": "shared",
        "revision": 1,
        "conditions_sha256": answer["conditions_sha256"],
        "from_namespace": pair.source,
        "dry_run": True,
        "matched": 2,
        "would_apply": 1,
        "applied": 0,
        "failed": 0,
        "noop": 0,
        "refused": 0,
        "already_copied": 1,
        "pending": 0,
        "truncated": False,
        "reasons": {},
        "applied_rows": [],
    }
    [row] = answer["rows"]
    for value in (row["memory_key"], row["memory_id"], row["content_sha256"]):
        assert value and value not in subject


def test_a_caller_who_cannot_read_the_source_gets_403_and_no_counts(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """A writer of the destination with no role on the source learns no count, and a
    viewer of the destination is refused by the role."""
    pair = _Pair(control_plane_url)
    pair.write("share/payroll", "payroll runs on the twenty-fifth")
    pair.save_rule()
    assert pair.run().json()["matched"] == 1

    writer = mint_test_token(
        org=pair.org, namespaces=[pair.team], roles=["admin", "writer"], subject="sa:feeder"
    )
    r = pair.run(writer)
    assert (r.status_code, r.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT"), r.text
    assert set(r.json()) == {"detail"}
    for leaked in ("matched", "would_apply", "share/payroll", "payroll runs"):
        assert leaked not in r.text
    # The refusal is the same when the source holds nothing the rule selects.
    empty = _Pair(control_plane_url)
    empty.save_rule()
    other = mint_test_token(
        org=empty.org, namespaces=[empty.team], roles=["admin", "writer"], subject="sa:feeder"
    )
    again = empty.run(other).json()["detail"]["message"]
    assert (
        again.replace(empty.org, pair.org).replace(empty.source, pair.source)
        == (r.json()["detail"]["message"])
    )

    viewer = mint_test_token(
        org=pair.org, namespaces=[pair.team, pair.source], roles=["viewer"], subject="sa:reader"
    )
    assert pair.run(viewer).status_code == 403


def test_a_revoked_source_grant_stops_the_preview(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """The source is checked on every call: a preview that worked under a grant is
    refused once the grant is revoked, with the rule and the token unchanged."""
    pair = _Pair(control_plane_url)
    pair.write("share/roster", "the on-call roster is published on thursdays")
    pair.save_rule()
    admin = mint_test_token(org=pair.org, namespaces=["*"], roles=["org_admin"], subject="boss")
    source = {"org": pair.org, "namespace": pair.source}
    registered = {**source, "owner_email": "boss", "visibility": "public"}
    ok(control_plane_url, admin, "namespace.register", {**registered, "join_policy": "approval"})
    ok(control_plane_url, admin, "grants.create", {**source, "subject": "alice", "role": "viewer"})
    acl_change_adopted()
    assert pair.run().json()["matched"] == 1

    assert ok(control_plane_url, admin, "grants.revoke", {**source, "subject": "alice"})["revoked"]
    acl_change_adopted()
    r = pair.run()
    assert (r.status_code, r.json()["detail"]["code"]) == (403, "AUTH_INSUFFICIENT"), r.text
    assert "matched" not in r.text


def test_the_preview_runs_through_loom_call(
    control_plane_url: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from loom import cli

    pair = _Pair(control_plane_url)
    pair.write("share/a", "backups are verified each morning")
    pair.write("share/b", "the staging database is refreshed weekly")
    pair.save_rule()
    monkeypatch.setenv("LOOM_API_KEY", pair.alice)
    capsys.readouterr()
    argv = ["call", "memory.copy_rule.run", "rule_id=shared", "limit:=1"]
    scope = ["--org", pair.org, "--namespace", pair.team, "--server", control_plane_url]
    assert cli.main([*argv, *scope]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["matched"], out["would_apply"], out["truncated"]) == (2, 2, False)
    assert [(row["memory_key"], row["status"]) for row in out["rows"]] == [
        ("share/a", "would_apply")
    ]
    assert out == pair.run(limit=1).json()


# ---------------------------------------------------------------- served_to

_SERVED = {"tags_all": ["share"], "served_to": {"readers": 3, "within_days": 30}}
_RECEIPT = ("ts", "org", "namespace", "kind", "item_key", "content_sha256", "operation")
_HASH = (
    "SELECT toString(content_sha256) FROM loom.memory FINAL WHERE org = {org:String} "
    "AND namespace = {ns:String} AND memory_key = {key:String}"
)
_READERS = (
    "SELECT uniqExact(lowerUTF8(actor)) FROM loom.read_receipts WHERE org = {org:String} "
    "AND namespace = {ns:String} AND kind = 'memory' AND item_key = {key:String}"
)
_USAGE_OFF = "a served_to condition needs read receipts, which are turned off on this deployment"


class _Served(_Pair):
    """A pair whose rule also asks that three readers other than the writer were served
    the memory's current content in the last 30 days."""

    def __init__(self, base: str, ch_client: Any) -> None:
        super().__init__(base)
        self.ch, self.conditions = ch_client, _SERVED

    def sha(self, key: str) -> str:
        """The stored content hash of the source's `key`."""
        at = {"org": self.org, "ns": self.source, "key": key}
        return str(self.ch.query(_HASH, parameters=at).result_rows[0][0])

    def serve(self, key: str, *readers: str, **over: Any) -> None:
        """One receipt a reader, written to the store: each was served the current
        content of `key` a minute ago. `sha`, `at`, `user_id` and `times` change the
        hash, the time, the user every read ran as and the receipts a reader."""
        at = over.get("at") or datetime.now(UTC) - timedelta(minutes=1)
        sha = over["sha"] if "sha" in over else self.sha(key)
        row = [at, self.org, self.source, "memory", key, sha, "memory.search"]
        self.ch.insert(
            "loom.read_receipts",
            [
                [*row, reader, over.get("user_id", "-")]
                for reader in readers
                for _ in range(int(over.get("times", 1)))
            ],
            column_names=[*_RECEIPT, "actor", "user_id"],
        )

    def matched(self) -> list[str]:
        """The keys a preview matches; every one of them is listed."""
        r = self.run()
        assert r.status_code == 200, r.text
        out = r.json()
        keys = [row["memory_key"] for row in out["rows"]]
        assert out["matched"] == len(keys) and not out["reasons"]
        return keys


def _refusal(r: httpx.Response) -> tuple[int, str, str, str]:
    detail = r.json()["detail"]
    return r.status_code, detail["code"], detail.get("reason", ""), detail["message"]


def test_a_row_three_others_read_matches_and_one_two_others_read_does_not(
    control_plane_url: str, ch_client: Any
) -> None:
    """The receipts are the ones the server writes for reads made with three other
    people's tokens. Before any read nothing matches, and the answer names no reader."""
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/popular", "the deploy window opens at nine")
    pair.write("share/quiet", "the build cache is cleared on fridays")
    pair.save_rule()
    assert pair.matched() == []
    readers = {name: person(pair.org, [pair.source], name, "viewer") for name in ("bob", "carol")}
    readers["dan"] = person(pair.org, [pair.source], "dan", "viewer")
    at = {"org": pair.org, "namespace": pair.source, "agent": "w"}

    def read(key: str) -> int:
        """Each reader of `key` reads it again; the readers recorded so far."""
        seen = {"org": pair.org, "ns": pair.source, "key": key}
        for name, token in readers.items():
            if key == "share/popular" or name != "dan":
                assert ok(control_plane_url, token, "memory.get", {**at, "memory_key": key})[
                    "found"
                ]
        return int(ch_client.query(_READERS, parameters=seen).result_rows[0][0])

    wait_until(
        lambda: read("share/popular") >= 3 and read("share/quiet") >= 2,
        max_wait=60.0,
        interval=1.0,
        description="the receipts of the three readers",
    )
    r = pair.run()
    assert pair.matched() == ["share/popular"]
    for name in readers:
        assert name not in r.text


def test_the_writers_reads_do_not_count_when_the_actor_carries_a_kind(
    control_plane_url: str, ch_client: Any
) -> None:
    """The memory's actor is `human:alice` and a receipt names `alice`: compared as
    stored, the writer would count as a third reader of her own memory."""
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/own", "the writer read this one herself")
    pair.save_rule()
    pair.serve("share/own", "Alice", "bob", "carol")
    assert pair.matched() == []
    pair.serve("share/own", "dan")
    assert pair.matched() == ["share/own"]


def test_reads_of_an_earlier_content_do_not_count(control_plane_url: str, ch_client: Any) -> None:
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/edited", "support rotates on mondays")
    pair.save_rule()
    pair.serve("share/edited", "bob", "carol", "dan")
    assert pair.matched() == ["share/edited"]
    earlier = pair.sha("share/edited")
    pair.write("share/edited", "support rotates on tuesdays")
    assert pair.sha("share/edited") != earlier
    assert pair.matched() == []
    # Served again, at its new content, it matches.
    pair.serve("share/edited", "bob", "carol", "dan")
    assert pair.matched() == ["share/edited"]


def test_a_receipt_with_no_content_hash_does_not_count(
    control_plane_url: str, ch_client: Any
) -> None:
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/hashed", "invoices close on the last business day")
    pair.write("share/unhashed", "the pager escalates after ten minutes")
    pair.save_rule()
    pair.serve("share/hashed", "bob", "carol", "dan")
    pair.serve("share/unhashed", "bob", "carol", "dan", sha="")
    assert pair.matched() == ["share/hashed"]


def test_reads_older_than_the_window_do_not_count(control_plane_url: str, ch_client: Any) -> None:
    """Two readers inside the window and one an hour before it opened."""
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/recent", "backups are verified each morning")
    pair.write("share/stale", "the legacy importer runs every sunday night")
    pair.save_rule()
    now = datetime.now(UTC)
    pair.serve("share/recent", "bob", "carol", "dan", at=now - timedelta(days=29))
    pair.serve("share/stale", "bob", "carol")
    pair.serve("share/stale", "dan", at=now - timedelta(days=30, hours=1))
    assert pair.matched() == ["share/recent"]


def test_one_reader_reading_ten_times_is_one_reader(control_plane_url: str, ch_client: Any) -> None:
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/thrice", "the staging database is refreshed weekly")
    pair.write("share/again", "the office wifi password changes each quarter")
    pair.save_rule()
    pair.serve("share/thrice", "bob", "carol", "dan")
    pair.serve("share/again", "bob", times=10)
    pair.serve("share/again", "carol")
    assert pair.matched() == ["share/thrice"]


def test_a_reader_who_read_as_a_user_is_counted_as_that_user(
    control_plane_url: str, ch_client: Any
) -> None:
    """One service account's reads for three users are three readers, and its reads
    for no user are one."""
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/for-users", "the on-call roster is published on thursdays")
    pair.write("share/for-nobody", "payroll runs on the twenty-fifth")
    pair.save_rule()
    for user in ("erin", "frank", "Gina"):
        pair.serve("share/for-users", "sa:assistant", user_id=user)
    pair.serve("share/for-nobody", "sa:assistant", times=3)
    assert pair.matched() == ["share/for-users"]


@pytest.fixture
def receipts(control_plane_url: str) -> Iterator[Callable[[bool], None]]:
    """Turns read receipts off and on for every process of the server; the override is
    cleared afterwards."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(base_url=control_plane_url, timeout=10.0, headers=headers) as c:

        def switch(on: bool) -> None:
            change = {"clear": True} if on else {"value": False}
            r = c.post("/v1/admin/settings.set", json={"name": "read_receipts_enabled", **change})
            assert r.status_code == 200, r.text
            overrides_adopted_sync()

        try:
            yield switch
        finally:
            clear = {"name": "read_receipts_enabled", "clear": True}
            cleared = c.post("/v1/admin/settings.set", json=clear)
            if "no override to reset" not in cleared.text:  # the test left one set
                assert cleared.status_code == 200, cleared.text
                overrides_adopted_sync()


def test_a_save_is_refused_when_receipts_are_off(
    control_plane_url: str, ch_client: Any, receipts: Callable[[bool], None]
) -> None:
    """Nothing is stored: the rule saved before the refusal stays the namespace's only
    one, and the same body is stored once receipts are on."""
    pair = _Served(control_plane_url, ch_client)
    plain = {"rule_id": "plain", "from_namespace": pair.source, "conditions": {"pinned": True}}
    ok(control_plane_url, pair.alice, "memory.copy_rule.set", {**pair.scope, **plain})
    rule = {"rule_id": "shared", "from_namespace": pair.source, "conditions": _SERVED}
    receipts(False)
    r = post(control_plane_url, pair.alice, "memory.copy_rule.set", {**pair.scope, **rule})
    assert _refusal(r) == (422, "VALIDATION_FAILED", "usage_unavailable", _USAGE_OFF), r.text
    listed = ok(control_plane_url, pair.alice, "memory.copy_rule.list", pair.scope)["rules"]
    assert [rule["rule_id"] for rule in listed] == ["plain"]
    receipts(True)
    pair.save_rule()
    [_, saved] = ok(control_plane_url, pair.alice, "memory.copy_rule.list", pair.scope)["rules"]
    assert (saved["conditions"], saved["readable"]) == (_SERVED, True)


def test_a_run_is_refused_when_receipts_were_turned_off(
    control_plane_url: str, ch_client: Any, receipts: Callable[[bool], None]
) -> None:
    """A stored rule that holds the condition is refused, never answered as a rule
    nothing matches: its preview and its run are 422 and propose nothing, and the run
    proposes once receipts are on again."""
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/read", "the staging cluster drains before a deploy")
    pair.save_rule()
    rule = {"rule_id": "shared", "from_namespace": pair.source, "conditions": _SERVED}
    enabled = {**pair.scope, **rule, "enabled": True}
    assert not ok(control_plane_url, pair.alice, "memory.copy_rule.set", enabled)["revised"]
    pair.serve("share/read", "bob", "carol", "dan")
    assert pair.matched() == ["share/read"]

    receipts(False)
    for call in ({}, {"dry_run": False, "revision": 1}):
        r = pair.run(**call)
        assert _refusal(r) == (422, "VALIDATION_FAILED", "usage_unavailable", _USAGE_OFF), r.text
    held = "SELECT count() FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String}"
    at = {"org": pair.org, "ns": pair.team}
    assert ch_client.query(held, parameters=at).result_rows[0][0] == 0

    receipts(True)
    ran = pair.run(dry_run=False, revision=1).json()
    assert (ran["matched"], ran["applied"]) == (1, 1)
    assert ch_client.query(held, parameters=at).result_rows[0][0] == 1


def test_a_rule_with_a_condition_this_build_does_not_know_is_unreadable(
    control_plane_url: str, ch_client: Any
) -> None:
    """A stored `served_to` with a key this build does not know stands in for a later
    build's condition: the rule lists as unreadable and its preview and run are
    refused, never evaluated as the conditions this build does know."""
    pair = _Served(control_plane_url, ch_client)
    pair.write("share/read", "the staging cluster drains before a deploy")
    pair.save_rule()
    pair.serve("share/read", "bob", "carol", "dan")
    assert pair.matched() == ["share/read"]
    stored = (
        "SELECT * FROM loom.memory_copy_rules FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND rule_id = 'shared'"
    )
    [row] = ch_client.query(stored, parameters={"org": pair.org, "ns": pair.team}).named_results()
    later = '{"served_to":{"consumer":"cli","readers":1,"within_days":30},"tags_all":["share"]}'
    newer = {**row, "conditions": later, "version": int(row["version"]) + 1, "enabled": True}
    ch_client.insert("loom.memory_copy_rules", [list(newer.values())], column_names=list(newer))

    [listed] = ok(control_plane_url, pair.alice, "memory.copy_rule.list", pair.scope)["rules"]
    assert (listed["readable"], listed["conditions"]) == (False, json.loads(later))
    for call in ({}, {"dry_run": False, "revision": 1}):
        r = pair.run(**call)
        assert (r.status_code, r.json()["detail"]["code"]) == (422, "VALIDATION_FAILED"), r.text
        assert "cannot evaluate the conditions" in r.json()["detail"]["message"]
        assert "matched" not in r.text


def test_a_rule_with_served_to_runs_under_the_postgres_authority(
    control_plane_url: str, ch_client: Any
) -> None:
    """Where Postgres holds live memory each candidate is replaced by the authority's
    head, and the receipts are looked up by that head's content hash. A memory three
    others were served matches and one two others were served does not. After an edit
    the receipts of the earlier content stop counting, and a run proposes the memory
    once its new content was served."""
    with httpx.Client(base_url=control_plane_url, timeout=10.0) as c:
        if c.get("/v1/health").json().get("storage_authority") != "postgres":
            pytest.skip("the server under test is not of the Postgres authority")
    pair = _Served(control_plane_url, ch_client)
    first = pair.write("share/read", "the staging cluster drains before a deploy")
    quiet = pair.write("share/quiet", "the build cache is cleared on fridays")
    rule = {"rule_id": "shared", "from_namespace": pair.source, "conditions": _SERVED}
    enabled = {**pair.scope, **rule, "enabled": True}
    ok(control_plane_url, pair.alice, "memory.copy_rule.set", enabled)
    # The hash each write answered: the store's own copy of the row may be behind.
    pair.serve("share/read", "bob", "carol", "dan", sha=first["content_sha256"])
    pair.serve("share/quiet", "bob", "carol", sha=quiet["content_sha256"])
    assert pair.matched() == ["share/read"]

    edited = pair.write("share/read", "the staging cluster drains after a deploy")
    assert edited["content_sha256"] != first["content_sha256"]
    assert pair.matched() == []
    pair.serve("share/read", "bob", "carol", "dan", sha=edited["content_sha256"])
    r = pair.run(dry_run=False, revision=1)
    assert r.status_code == 200, r.text
    ran = r.json()
    assert (ran["matched"], ran["applied"], ran["failed"]) == (1, 1, 0)
    [row] = ran["rows"]
    assert (row["memory_key"], row["status"], row["content_sha256"]) == (
        "share/read",
        "applied",
        edited["content_sha256"],
    )


def test_a_busy_source_previews_inside_the_statement_ceilings(
    control_plane_url: str, ch_client: Any
) -> None:
    """50,000 memories and 2,000,000 receipts over 90 days, written to the store: 40
    receipts a memory, from three readers for one memory in a hundred and from two for
    the rest. The preview of a 90-day rule answers the 500 in under 5 seconds, which a
    statement past a caller-shaped ceiling would refuse."""
    pair = _Served(control_plane_url, ch_client)
    pair.conditions = {"tags_all": ["share"], "served_to": {"readers": 3, "within_days": 90}}
    pair.save_rule()
    at = {"org": pair.org, "ns": pair.source}
    ch_client.command(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, tags, actor, content_sha256, memory_id) "
        "SELECT {org:String}, {ns:String}, 'w', '-', '-', concat('busy/', leftPad(toString(number), "
        "5, '0')), 'semantic', concat('\"fact ', toString(number), '\"'), 1, ['share'], "
        "'human:alice', lower(hex(SHA256(toString(number)))), generateUUIDv4() "
        "FROM numbers(50000)",
        parameters=at,
    )
    ch_client.command(
        "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, content_sha256, "
        "operation, actor) "
        "SELECT now() - toIntervalSecond(60 + (number * 3) % 7689600), {org:String}, {ns:String}, "
        "'memory', concat('busy/', leftPad(toString(number % 50000), 5, '0')), "
        "lower(hex(SHA256(toString(number % 50000)))), 'memory.search', "
        "concat('reader-', toString(intDiv(number, 50000) % if(number % 100 = 0, 3, 2))) "
        "FROM numbers(2000000)",
        parameters=at,
    )
    receipts = "SELECT count() FROM loom.read_receipts WHERE org = {org:String}"
    assert ch_client.query(receipts, parameters=at).result_rows[0][0] == 2_000_000

    started = time.monotonic()
    r = pair.run(limit=1)
    elapsed = time.monotonic() - started
    assert r.status_code == 200, r.text
    out = r.json()
    # Every match past the rule's bound of undecided proposals waits for room.
    assert (out["matched"], out["would_apply"], out["truncated"]) == (500, 25, False)
    assert out["reasons"] == {"deferred": 475}
    assert elapsed < 5.0, f"the preview took {elapsed:.1f} s"
