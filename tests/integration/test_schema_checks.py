"""Schema checks against a running server: an admin attaches a check to a shared
memory and to a document, an equal definition writes nothing, a stale hash is refused
with the live one, a detach ends the check, both erasure scopes cover the table, twenty
sets of one target at once leave one definition in force, twenty sets of new
targets at 490 checks attach exactly ten, a reader of the namespace gets and lists its
checks with their states while no other tenant reads one, and the list answers inside
its budget at the size it is designed for. The weekly reminder's pass, run in this
process, counts 50 drifted checks of 500 with one statement on the table, and eight
passes at once, one of which cannot read the checks, leave one task for the week."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

import httpx
import pytest

from server.core.ch import query_tag
from server.core.datetimes import naive_utc_now
from server.core.hashing import served_content_sha256
from server.knowledge.app import schema_checks as checks_app
from server.knowledge.domain.schema_checks import MAX_CHECKS
from server.memory.app import reminders as reminder_pass
from server.memory.domain import reminders as reminder_rules
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.tasks.domain.reminders import REMINDER_KIND
from tests.integration._resources import letters_id, unique_org
from tests.integration.test_namespace_reminder import passes_of, server_ch  # noqa: F401 — fixture

AGENT = "docs"
ZERO_UUID = str(uuid.UUID(int=0))
ORDERS = [
    {"database": "sales", "table": "orders", "column": "total", "type": "Nullable(Float64)"},
    {"database": "sales", "table": "orders", "column": "id", "type": ""},
]
STORED_ORDERS = [
    {"database": "sales", "table": "orders", "column": "id", "type": ""},
    {"database": "sales", "table": "orders", "column": "total", "type": "Float64"},
]
RUNS = [{"database": "ops", "table": "runs", "column": "id", "type": "UUID"}]
# What knowledge.schema_checks.get answers for a target with no attached check.
_NOT_FOUND = {"found": False, "item": None, "results": [], "next_before": None}


def _note() -> str:
    """A random note of letters alone: a run of digits in a hex note now and then reads as
    a card number, and a memory graded high serves no hash, so its check reads missing."""
    return letters_id()


def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    with httpx.Client(base_url=base, timeout=120.0) as c:
        return c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _settled(send: Any) -> httpx.Response:
    """The answer to `send()` once the namespace's lease or its rate limit lets the
    call through: a 503 or a 429 waits the time the refusal names and is sent again,
    sixty sends in all. Any other answer is returned as it came."""
    for _ in range(59):
        r = send()
        if r.status_code not in (429, 503):
            return r
        time.sleep(float(r.json()["detail"].get("retry_after_s") or 1))
    return send()


class _Team:
    """A registered namespace with an admin, a registration row per source asked for,
    and a shared memory per key asked for."""

    def __init__(
        self, url: str, mint: Any, ch_client: Any, label: str, *, org: str | None = None
    ) -> None:
        self.url, self.mint, self.ch = url, mint, ch_client
        self.org, self.ns = org or unique_org(label), f"team-{uuid.uuid4().hex[:8]}"
        self.base = {"org": self.org, "namespace": self.ns}
        self.admin = mint(org=self.org, namespaces=[self.ns], roles=["admin"], subject="lead")
        self.call("namespace.register", owner_email="lead")

    def call(self, op: str, token: str | None = None, **body: Any) -> dict[str, Any]:
        r = _settled(lambda: self.refused(op, token, **body))
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
        return dict(r.json())

    def refused(self, op: str, token: str | None = None, **body: Any) -> httpx.Response:
        return _post(self.url, token or self.admin, op, {**self.base, **body})

    def register(self, name: str, databases: list[str], *, query_log: bool = True) -> None:
        """A live registration row, written as the registration's store writes it. No
        host is contacted: a set reads the row's name, databases and tombstone."""
        from server.knowledge.store.query_history import _COLUMNS, TABLE

        row = {
            **self.base,
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "name": name,
            "source_id": str(uuid.uuid4()),
            "host": "db.example",
            "port": 8443,
            "secure": True,
            "user": "reader",
            "password_enc": "",
            "cluster": "",
            "databases": databases,
            "actor": "process:lead",
            "source_class": "asserted",
            "created_at": datetime.now(UTC).replace(tzinfo=None, microsecond=0),
            "tombstoned_at": None,
            "version": time.time_ns(),
            "query_log": query_log,
        }
        columns = _COLUMNS.split(", ")
        self.ch.insert(TABLE, [[row[c] for c in columns]], column_names=columns)

    def remember(self, key: str) -> str:
        """A shared memory whose text no other row shares, and the hash memory.get
        serves with it."""
        value = f"{key} reads sales.orders; note {_note()}."
        self.call("memory.set", agent=AGENT, memory_key=key, value=value)
        return str(self.call("memory.get", agent=AGENT, memory_key=key)["content_sha256"])

    def target(self, key: str) -> dict[str, str]:
        return {"target_kind": "memory", "target_key": key, "agent": AGENT}

    def set(self, key: str, sha: str | None, token: str | None = None, **fields: Any) -> Any:
        body = {"source": "warehouse", "objects": ORDERS, **self.target(key), **fields}
        if sha is not None:
            body["if_match_sha256"] = sha
        return self.refused("knowledge.schema_checks.set", token, **body)

    def detach(self, key: str, **fields: Any) -> httpx.Response:
        return self.refused(
            "knowledge.schema_checks.set", **{**self.target(key), **fields}, objects=[]
        )

    def person(self, subject: str, role: str = "admin") -> str:
        from server.auth.jwt import mint_token

        return mint_token(
            subject=subject,
            org=self.org,
            namespaces=[self.ns],
            roles=[role],
            ttl_seconds=600,
            is_service_account=False,
        )


_COLUMNS = (
    "namespace, agent, user_id, session_id, target_kind, target_key, event, "
    "toString(event_id) AS event_id, toString(definition_id) AS definition_id, target_sha256, "
    "target_version, source_name, toString(source_id) AS source_id, objects, outcome, reason, "
    "ok_count, evidence, actor, source_class, at"
)


def _rows(ch_client: Any, org: str) -> list[dict[str, Any]]:
    """Every row of the org, in the order one target's rows are read."""
    result = ch_client.query(
        f"SELECT {_COLUMNS} FROM loom.knowledge_schema_checks WHERE org = {{org:String}} "
        "ORDER BY namespace, target_kind, target_key, agent, at, event_id",
        parameters={"org": org},
    )
    return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]


def test_set_then_set_again_then_detach_round_trips(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """An admin attaches a check, an equal definition in another order writes nothing,
    a change appends a definition, a stale hash answers the live one, and a detach ends
    the check; every stored column is read back. Only an admin sets a check."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-round-trip")
    team.register("warehouse", ["sales", "ops"])
    team.register("checks-only", ["sales"], query_log=False)
    sha = team.remember("recipes/orders")
    version = team.call("memory.get", agent=AGENT, memory_key="recipes/orders")["version"]

    for role in ("viewer", "writer"):
        token = mint_test_token(org=team.org, namespaces=[team.ns], roles=[role], subject=role)
        assert team.set("recipes/orders", sha, token).status_code == 403
    narrowed = mint_test_token(
        org=team.org,
        namespaces=[team.ns],
        roles=["admin"],
        subject="narrow",
        read_user_id="u1",
        read_scope="own_user",
    )
    assert team.set("recipes/orders", sha, narrowed).status_code == 403
    assert _rows(ch_client, team.org) == []

    first = team.set("recipes/orders", sha)
    assert first.status_code == 200, first.text
    item = first.json()["item"]
    assert first.json()["changed"] is True
    assert item == {
        "target_kind": "memory",
        "target_key": "recipes/orders",
        "agent": AGENT,
        "source": "warehouse",
        "objects": STORED_ORDERS,
        "definition_id": item["definition_id"],
        "defined_by": "process:lead",
        "defined_at": item["defined_at"],
        "of_current_content": True,
        "state": "never_run",
        "last_result": None,
    }
    assert sha not in first.text
    [row] = _rows(ch_client, team.org)
    assert row == {
        "namespace": team.ns,
        "agent": AGENT,
        "user_id": "-",
        "session_id": "-",
        "target_kind": "memory",
        "target_key": "recipes/orders",
        "event": "define",
        "event_id": item["definition_id"],
        "definition_id": item["definition_id"],
        "target_sha256": sha,
        "target_version": version,
        "source_name": "warehouse",
        "source_id": ZERO_UUID,
        "objects": json.dumps(STORED_ORDERS, separators=(",", ":")),
        "outcome": "",
        "reason": "",
        "ok_count": 0,
        "evidence": "[]",
        "actor": "process:lead",
        "source_class": "asserted",
        "at": row["at"],
    }
    assert row["at"].replace(tzinfo=UTC) == datetime.fromisoformat(item["defined_at"])

    # The same objects in another order.
    again = team.set("recipes/orders", sha, objects=list(reversed(ORDERS)))
    assert again.status_code == 200, again.text
    assert again.json() == {"changed": False, "item": item}
    assert len(_rows(ch_client, team.org)) == 1

    # A source of the other form and other objects: a new definition of the target.
    changed = team.set("recipes/orders", sha, source="checks-only", objects=ORDERS[:1])
    assert changed.status_code == 200, changed.text
    second = changed.json()["item"]
    assert changed.json()["changed"] and second["definition_id"] != item["definition_id"]
    assert (second["source"], second["objects"]) == ("checks-only", STORED_ORDERS[1:])

    # Refusals write nothing: a database the source does not list, an unknown source,
    # a missing target, and a hash of other content, which answers the live one.
    outside = team.set("recipes/orders", sha, source="checks-only", objects=RUNS)
    assert outside.status_code == 422, outside.text
    assert outside.json()["detail"]["message"] == (
        "objects[0].database: ops is not a database of the source"
    )
    unknown = team.set("recipes/orders", sha, source="nowhere")
    assert unknown.status_code == 422, unknown.text
    assert unknown.json()["detail"]["message"] == (
        f"source: nowhere is not a registered source of {team.ns}"
    )
    missing = team.set("recipes/absent", sha)
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"]["code"] == "RESOURCE_NOT_FOUND"
    stale = team.set("recipes/orders", "f" * 64)
    assert stale.status_code == 409, stale.text
    assert stale.json()["detail"]["code"] == "PRECONDITION_FAILED"
    assert stale.json()["detail"]["current_sha256"] == sha
    assert [r["event"] for r in _rows(ch_client, team.org)] == ["define", "define"]

    # The content changes: the hash that was read attaches nothing, the new one does.
    edited = team.remember("recipes/orders")
    assert edited != sha and team.set("recipes/orders", sha).status_code == 409
    rebound = team.set("recipes/orders", edited, source="checks-only", objects=ORDERS[:1])
    assert rebound.status_code == 200 and rebound.json()["changed"], rebound.text

    # A detach names the definition it ends and needs no hash; a second finds nothing.
    detached = team.detach("recipes/orders")
    assert detached.status_code == 200, detached.text
    assert detached.json() == {"changed": True, "item": None}
    assert team.detach("recipes/orders").json() == {"changed": False, "item": None}
    rows = _rows(ch_client, team.org)
    assert [r["event"] for r in rows] == ["define", "define", "define", "remove"]
    assert [r["at"] for r in rows] == sorted({r["at"] for r in rows})
    remove = rows[-1]
    assert remove["definition_id"] == rebound.json()["item"]["definition_id"]
    assert remove["event_id"] != remove["definition_id"]
    assert (remove["target_sha256"], remove["target_version"]) == ("", 0)
    assert (remove["source_name"], remove["objects"]) == ("", "[]")
    assert (remove["actor"], remove["source_class"]) == ("process:lead", "asserted")
    assert (remove["user_id"], remove["session_id"]) == ("-", "-")

    # The audit row of a set holds the target's address and no declared object.
    audit = ch_client.query(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String} "
        "AND event_type = 'knowledge.schema_checks.set'",
        parameters={"org": team.org},
    ).result_rows
    assert audit and all("recipes/orders" in subject for (subject,) in audit)
    assert not [subject for (subject,) in audit if "total" in subject or "Float64" in subject]


def test_a_document_takes_a_check_and_one_users_document_does_not(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A document of the namespace is a target by the hash knowledge.get serves, stored
    with agent '-' whatever the call carries; a detach after the document is deleted
    still ends the check."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-document")
    team.register("warehouse", ["sales"])
    uri = "handbook/orders.md"
    text = f"Orders are read from sales.orders. Note {uuid.uuid4().hex}."
    team.call("knowledge.add", source_uri=uri, title="Orders", content=text)
    read = team.call("knowledge.get", source_uri=uri)
    target = {"target_kind": "document", "target_key": uri, "agent": AGENT}
    attached = team.set("", read["content_sha256"], **target)
    assert attached.status_code == 200, attached.text
    assert attached.json()["item"]["agent"] == "-"
    [row] = _rows(ch_client, team.org)
    assert (row["target_kind"], row["target_key"], row["agent"]) == ("document", uri, "-")
    assert row["target_sha256"] == read["content_sha256"]

    absent = team.set("", read["content_sha256"], **{**target, "target_key": "handbook/none.md"})
    assert absent.status_code == 404, absent.text

    team.call("knowledge.delete", source_uri=uri)
    gone = team.set("", read["content_sha256"], **target, objects=ORDERS[:1])
    assert gone.status_code == 404, gone.text
    detached = team.refused("knowledge.schema_checks.set", **target, objects=[])
    assert detached.status_code == 200, detached.text
    assert detached.json() == {"changed": True, "item": None}
    assert [r["event"] for r in _rows(ch_client, team.org)] == ["define", "remove"]


@pytest.mark.slow
def test_namespace_erasure_removes_the_rows_and_user_erasure_blanks_the_actor(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A user erasure replaces the user as the principal of the rows they wrote, with
    a subject that has upper-case letters, and leaves the rows and another person's
    name; a namespace erasure deletes the namespace's rows and leaves another
    namespace's."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-erase")
    team.register("warehouse", ["sales"])
    user = f"Ana-{uuid.uuid4().hex[:8]}@Example.com"
    as_user = team.person(user)
    org_admin = mint_test_token(
        org=team.org, namespaces=["*"], roles=["org_admin", "admin", "writer"], subject="ops"
    )
    kept = _Team(control_plane_url, mint_test_token, ch_client, "", org=team.org)
    kept.register("warehouse", ["sales"])
    assert kept.set("recipes/kept", kept.remember("recipes/kept")).status_code == 200

    mine, theirs = team.remember("recipes/mine"), team.remember("recipes/theirs")
    assert team.set("recipes/mine", mine, as_user).status_code == 200
    assert team.set("recipes/theirs", theirs).status_code == 200
    written = {r["target_key"]: r["actor"] for r in _rows(ch_client, team.org)}
    assert written == {
        "recipes/kept": "process:lead",
        "recipes/mine": f"human:{user.lower()}",
        "recipes/theirs": "process:lead",
    }

    erased = _settled(
        lambda: _post(
            control_plane_url,
            org_admin,
            "erasure.request",
            {
                "org": team.org,
                "scope_type": "user_id",
                "scope_value": user,
                "requester": "ops@example.com",
            },
        )
    )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text
    assert {r["target_key"]: r["actor"] for r in _rows(ch_client, team.org)} == {
        **written,
        "recipes/mine": "<erased>",
    }
    # The definition stays in force, and reads as written by an erased principal.
    again = team.set("recipes/mine", mine)
    assert again.status_code == 200, again.text
    assert (again.json()["changed"], again.json()["item"]["defined_by"]) == (False, "<erased>")

    erased = _settled(
        lambda: _post(
            control_plane_url,
            org_admin,
            "erasure.request",
            {
                "org": team.org,
                "scope_type": "namespace",
                "scope_value": team.ns,
                "requester": "ops@example.com",
            },
        )
    )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text
    assert [(r["namespace"], r["target_key"]) for r in _rows(ch_client, team.org)] == [
        (kept.ns, "recipes/kept")
    ]


def test_twenty_concurrent_sets_of_one_target_leave_one_definition_in_force(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Twenty sets of one target sent together, ten of each of two declarations: every
    call is answered, the rows are stamped in strictly rising time, no two successive
    rows hold an equal definition, and the newest row is the definition the last
    answer that changed something names. Fails when the namespace's lease does not
    cover the read of the newest row and the write."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-race")
    team.register("warehouse", ["sales", "ops"])
    sha = team.remember("recipes/orders")
    declarations = [ORDERS, RUNS] * 10

    def one(objects: list[dict[str, str]]) -> httpx.Response:
        return _settled(lambda: team.set("recipes/orders", sha, objects=objects))

    with ThreadPoolExecutor(max_workers=20) as pool:
        answers = list(pool.map(one, declarations))
    assert [a.status_code for a in answers] == [200] * 20, [a.text[:200] for a in answers]
    rows = _rows(ch_client, team.org)
    assert rows and {r["event"] for r in rows} == {"define"}
    stamps = [r["at"] for r in rows]
    assert stamps == sorted(set(stamps))
    assert all(a["objects"] != b["objects"] for a, b in zip(rows, rows[1:], strict=False))
    changed = [a.json()["item"] for a in answers if a.json()["changed"]]
    assert sorted(i["definition_id"] for i in changed) == sorted(r["event_id"] for r in rows)
    last = max(changed, key=lambda i: datetime.fromisoformat(i["defined_at"]))
    assert rows[-1]["event_id"] == last["definition_id"]
    # Every answer that changed nothing names a definition that was stored.
    stored = {r["event_id"] for r in rows}
    assert {a.json()["item"]["definition_id"] for a in answers} <= stored


def test_twenty_sets_of_new_targets_at_490_checks_attach_exactly_ten(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """Twenty sets of twenty new targets sent together in a namespace that holds 490
    checks: ten attach, ten are refused by the ceiling, and the namespace holds 500.
    Fails when the ceiling is read outside the namespace's lease."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-ceiling")
    team.register("warehouse", ["sales"])
    columns = [
        "org",
        "namespace",
        "target_kind",
        "target_key",
        "at",
        "event",
        "event_id",
        "definition_id",
        "target_sha256",
        "source_name",
        "objects",
        "actor",
        "source_class",
    ]
    seeded = []
    for i in range(MAX_CHECKS - 10):
        event_id = str(uuid.uuid4())
        seeded.append(
            [
                team.org,
                team.ns,
                "memory",
                f"seeded/{i}",
                datetime(2026, 1, 1),
                "define",
                event_id,
                event_id,
                "a" * 64,
                "warehouse",
                "[]",
                "process:lead",
                "asserted",
            ]
        )
    ch_client.insert("loom.knowledge_schema_checks", seeded, column_names=columns)
    hashes = {f"recipes/new-{i}": team.remember(f"recipes/new-{i}") for i in range(20)}

    def one(key: str) -> httpx.Response:
        return _settled(lambda: team.set(key, hashes[key]))

    with ThreadPoolExecutor(max_workers=20) as pool:
        answers = list(pool.map(one, hashes))
    statuses = sorted(a.status_code for a in answers)
    assert statuses == [200] * 10 + [422] * 10, [a.text[:200] for a in answers]
    refusals = {a.json()["detail"]["message"] for a in answers if a.status_code == 422}
    assert refusals == {f"{team.ns} has 500 schema checks; detach one first"}
    attached = ch_client.query(
        "SELECT count() FROM (SELECT argMax(event, (at, event_id)) AS e "
        "FROM loom.knowledge_schema_checks WHERE org = {org:String} "
        "GROUP BY namespace, target_kind, target_key, agent HAVING e = 'define')",
        parameters={"org": team.org},
    ).result_rows[0][0]
    assert attached == MAX_CHECKS
    # Changing an attached check at the ceiling is not counted, and a detach frees a place.
    held = next(a for a in answers if a.status_code == 200).json()["item"]["target_key"]
    changed = _settled(lambda: team.set(held, hashes[held], objects=ORDERS[:1]))
    assert changed.status_code == 200 and changed.json()["changed"], changed.text
    waiting = next(k for k, a in zip(hashes, answers, strict=True) if a.status_code == 422)
    assert _settled(lambda: team.set(waiting, hashes[waiting])).status_code == 422
    assert _settled(lambda: team.detach(held)).status_code == 200
    assert _settled(lambda: team.set(waiting, hashes[waiting])).status_code == 200


def test_a_second_tenant_lists_and_gets_nothing(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """A viewer of the namespace reads the check an admin attached through get and list,
    every field as it was set, and its state follows the memory. A viewer, a writer and
    an admin of another namespace of the organization, and a token of another
    organization, get the gate's refusal on both ops with nothing of the check in it,
    and read nothing in their own namespace. A token narrowed to one user reads none."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-read")
    nonce = uuid.uuid4().hex[:10]
    key, source, column = f"recipes/{nonce}", f"wh_{nonce}", f"col_{nonce}"
    declared = [{"database": "sales", "table": "orders", "column": column, "type": "UInt64"}]
    team.register(source, ["sales"])
    sha = team.remember(key)
    attached = team.set(key, sha, source=source, objects=declared)
    assert attached.status_code == 200, attached.text
    item = attached.json()["item"]
    assert (item["state"], item["objects"]) == ("never_run", declared)
    summary = {k: v for k, v in item.items() if k not in ("objects", "defined_by")}

    viewer = mint_test_token(org=team.org, namespaces=[team.ns], roles=["viewer"], subject="v")
    assert team.call("knowledge.schema_checks.get", viewer, **team.target(key)) == {
        "found": True,
        "item": item,
        "results": [],
        "next_before": None,
    }
    assert team.call("knowledge.schema_checks.list", viewer) == {
        "items": [summary],
        "counts": {"total": 1, "by_state": {"never_run": 1}},
    }
    assert team.call("knowledge.schema_checks.list", viewer, state=["missing"]) == {
        "items": [],
        "counts": {"total": 1, "by_state": {"never_run": 1}},
    }
    absent = team.call("knowledge.schema_checks.get", viewer, **team.target("recipes/none"))
    assert absent == _NOT_FOUND
    empty = team.refused("knowledge.schema_checks.get", viewer, **team.target(""))
    assert empty.status_code == 422, empty.text
    assert empty.json()["detail"]["message"] == "target_key: a memory target names its key"
    unknown = _settled(
        lambda: team.refused("knowledge.schema_checks.list", viewer, state=["checked"])
    )
    assert unknown.status_code == 422, unknown.text

    narrowed = mint_test_token(
        org=team.org,
        namespaces=[team.ns],
        roles=["viewer"],
        subject="narrow",
        read_user_id="u1",
        read_scope="own_user",
    )
    neighbour = _Team(control_plane_url, mint_test_token, ch_client, "checks-read", org=team.org)
    stranger = _Team(control_plane_url, mint_test_token, ch_client, "checks-read-other")
    others = [
        (neighbour, mint_test_token(org=team.org, namespaces=[neighbour.ns], roles=[role]))
        for role in ("viewer", "writer", "admin")
    ]
    others.append((stranger, mint_test_token(org=stranger.org, namespaces=["*"], roles=["admin"])))
    for _, token in [*others, (team, narrowed)]:
        for op, body in (
            ("knowledge.schema_checks.get", team.target(key)),
            ("knowledge.schema_checks.list", {}),
        ):
            r = _settled(partial(team.refused, op, token, **body))
            assert r.status_code == 403, f"{op}: {r.status_code} {r.text[:300]}"
            assert source not in r.text and column not in r.text and sha not in r.text
            assert key not in r.text
    for home, token in others:
        own = home.call("knowledge.schema_checks.get", token, **home.target(key))
        assert own == _NOT_FOUND
        assert home.call("knowledge.schema_checks.list", token) == {
            "items": [],
            "counts": {"total": 0, "by_state": {}},
        }

    # The state follows the memory: edited, then deleted; a detach ends the check.
    team.remember(key)
    edited = team.call("knowledge.schema_checks.get", viewer, **team.target(key))["item"]
    assert edited == {**item, "state": "out_of_date", "of_current_content": False}
    team.call("memory.delete", agent=AGENT, memory_key=key)
    listed = team.call("knowledge.schema_checks.list", viewer, state=["missing", "out_of_date"])
    assert listed == {
        "items": [{**summary, "state": "missing", "of_current_content": False}],
        "counts": {"total": 1, "by_state": {"missing": 1}},
    }
    for answer in (json.dumps(edited), json.dumps(listed)):
        assert sha not in answer
    assert team.detach(key).status_code == 200
    assert team.call("knowledge.schema_checks.get", viewer, **team.target(key)) == _NOT_FOUND
    assert team.call("knowledge.schema_checks.list", viewer)["counts"]["total"] == 0


# The size the list is designed for: 500 attached checks, each run hourly for a year.
_DESIGNED_RESULTS = MAX_CHECKS * 24 * 365
_SEED_COLUMNS = [
    "org",
    "namespace",
    "agent",
    "target_kind",
    "target_key",
    "at",
    "event",
    "event_id",
    "definition_id",
    "target_sha256",
    "source_name",
    "objects",
    "actor",
    "source_class",
]


def _seed_the_designed_size(team: _Team, keys: list[str]) -> None:
    """A `define` row of 200 declared columns for each of `keys`, 200 more targets
    defined and then detached, and a year of hourly `result` rows for every key, every
    tenth holding 200 failing findings."""
    objects = json.dumps(
        [
            {"database": "sales", "table": "orders", "column": f"c{n:03d}", "type": "String"}
            for n in range(200)
        ],
        separators=(",", ":"),
    )
    start = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=400)

    def row(key: str, event: str, at: datetime) -> list[Any]:
        event_id = str(uuid.uuid4())
        defines = event == "define"
        return [
            team.org,
            team.ns,
            AGENT,
            "memory",
            key,
            at,
            event,
            event_id,
            event_id,
            "a" * 64 if defines else "",
            "warehouse" if defines else "",
            objects if defines else "[]",
            "process:lead",
            "asserted",
        ]

    rows = [row(key, "define", start) for key in keys]
    for n in range(200):
        rows.append(row(f"detached/{n:03d}", "define", start))
        rows.append(row(f"detached/{n:03d}", "remove", start + timedelta(days=1)))
    team.ch.insert("loom.knowledge_schema_checks", rows, column_names=_SEED_COLUMNS)
    team.ch.command(
        """
        INSERT INTO loom.knowledge_schema_checks
            (org, namespace, agent, target_kind, target_key, at, event, event_id,
             definition_id, target_sha256, outcome, evidence, actor, source_class)
        WITH concat('[', arrayStringConcat(arrayMap(n -> concat(
                 '{"database":"sales","table":"orders","column":"c', leftPad(toString(n), 3, '0'),
                 '","finding":"missing"}'), range(200)), ','), ']') AS findings
        SELECT {org:String}, {ns:String}, {agent:String}, 'memory',
               concat('checks/term-', leftPad(toString(number % {checks:UInt32}), 3, '0')),
               {start:DateTime} + toIntervalDay(30)
                   + toIntervalHour(intDiv(number, {checks:UInt32})),
               'result', generateUUIDv4(), generateUUIDv4(), repeat('a', 64),
               if(number % 10 = 0, 'drift', 'passed'), if(number % 10 = 0, findings, '[]'),
               'process:lead', 'derived'
        FROM numbers({results:UInt64})
        """,
        parameters={
            "org": team.org,
            "ns": team.ns,
            "agent": AGENT,
            "checks": len(keys),
            "start": start,
            "results": _DESIGNED_RESULTS,
        },
    )


@pytest.mark.slow
def test_a_list_at_the_designed_size_answers_inside_its_budget(
    control_plane_url: str, mint_test_token, ch_client
) -> None:
    """500 attached checks of 200 declared columns over a year of hourly results, beside
    200 detached targets: the list holds exactly the 500 in under 1 MB, its p99 over 50
    calls is inside the op's budget, and each call issues one statement on the table,
    which reads neither `objects` nor `evidence`."""
    team = _Team(control_plane_url, mint_test_token, ch_client, "checks-designed-size")
    keys = [f"checks/term-{n:03d}" for n in range(MAX_CHECKS)]
    for at in range(0, len(keys), 100):
        entries = [
            {"memory_key": key, "value": f"{key} reads sales.orders; note {_note()}."}
            for key in keys[at : at + 100]
        ]
        team.call("memory.bulk_set", agent=AGENT, entries=entries)
    _seed_the_designed_size(team, keys)
    stored = ch_client.query(
        "SELECT count() FROM loom.knowledge_schema_checks "
        "WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": team.org, "ns": team.ns},
    ).result_rows[0][0]
    assert stored == _DESIGNED_RESULTS + MAX_CHECKS + 400

    team.call("knowledge.schema_checks.list")  # warm the caches a first call fills
    timings: list[float] = []
    request_ids: list[str] = []
    answer = None
    while len(timings) < 50:
        started = time.perf_counter()
        answer = team.refused("knowledge.schema_checks.list")
        took = (time.perf_counter() - started) * 1000
        if answer.status_code == 429:  # the namespace's pace, not the read's cost
            time.sleep(float(answer.json()["detail"].get("retry_after_s") or 1))
            continue
        assert answer.status_code == 200, answer.text[:300]
        timings.append(took)
        request_ids.append(answer.headers["X-Request-Id"])
    assert answer is not None and len(answer.content) < 1_000_000, len(answer.content)
    listed = answer.json()
    assert [i["target_key"] for i in listed["items"]] == keys
    assert listed["counts"] == {"total": MAX_CHECKS, "by_state": {"out_of_date": MAX_CHECKS}}

    # What each call read is checked before how long it took, so a slow run still says
    # whether the statement is the one designed.
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    statements = ch_client.query(
        "SELECT log_comment, columns FROM system.query_log "
        "WHERE type = 'QueryFinish' AND has(tables, 'loom.knowledge_schema_checks') "
        "AND event_date >= yesterday() "
        "AND splitByChar(' ', log_comment)[1] = 'knowledge.schema_checks.list' "
        "AND has({ids:Array(String)}, splitByChar(' ', log_comment)[2])",
        parameters={"ids": request_ids},
    ).result_rows
    assert len(statements) == len(request_ids), "one statement on the table for each call"
    assert len({comment.split(" ")[1] for comment, _ in statements}) == len(request_ids)
    read = {column.rsplit(".", 1)[1] for _, columns in statements for column in columns}
    assert "source_name" in read and not read & {"objects", "evidence"}, sorted(read)
    budget = OP_BUDGETS_P99_MS["knowledge.schema_checks.list"]
    assert sorted(timings)[int(len(timings) * 0.99)] <= budget, (sorted(timings)[-5:], budget)


# ---------------------------------------------------------------- the weekly reminder


def reminded(team: _Team) -> str:
    """An inbox the namespace owns, named for its weekly reminder."""
    inbox = f"{team.ns}-reviews"
    team.call("inbox.register", inbox=inbox, owner_agent="reviewer")
    team.call("namespace.register", owner_email="lead", reminder_inbox=inbox)
    return inbox


def reminders_of(team: _Team, inbox: str, token: str | None = None) -> list[dict[str, Any]]:
    """The namespace's reminder tasks, as `task.list` serves them to `token`."""
    listed = team.call("task.list", token, inbox=inbox, kinds=[REMINDER_KIND])
    return list(listed["tasks"])


# One pass over a namespace of 500 checks ends inside this many seconds.
_PASS_BUDGET_S = 30


@pytest.mark.slow
async def test_a_namespace_with_500_checks_stays_inside_the_pass_budget(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    server_ch: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """500 shared memories, each with a check attached to its live content, 50 of them
    with a `drift` result, and one open report. Fails when a pass counts another
    number than the list's 50, takes longer than its budget, sends more than one
    statement on the check table or reads `objects` or `evidence` with it. Then eight
    passes at once in the next week, the first read of the checks failing: fails when
    the pass that could not read them posts from its other counts, or the week ends
    with another number of tasks than one."""
    team = await asyncio.to_thread(
        _Team, control_plane_url, mint_test_token, ch_client, "checks-reminder"
    )
    inbox = await asyncio.to_thread(reminded, team)
    keys = [f"checks/term-{n:03d}" for n in range(MAX_CHECKS)]
    values = {key: f"{key} reads sales.orders; note {_note()}." for key in keys}
    for at in range(0, len(keys), 100):
        entries = [{"memory_key": key, "value": values[key]} for key in keys[at : at + 100]]
        await asyncio.to_thread(team.call, "memory.bulk_set", agent=AGENT, entries=entries)
    drifted = keys[::10]
    start = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(days=2)
    objects = json.dumps([STORED_ORDERS[0]], separators=(",", ":"))
    definitions = {key: str(uuid.uuid4()) for key in keys}

    def row(key: str, event: str, outcome: str = "") -> list[Any]:
        defines = event == "define"
        return [
            team.org,
            team.ns,
            AGENT,
            "memory",
            key,
            start if defines else start + timedelta(days=1),
            event,
            definitions[key] if defines else str(uuid.uuid4()),
            definitions[key],
            served_content_sha256(values[key]),
            "warehouse",
            objects if defines else "[]",
            "process:lead",
            "asserted" if defines else "derived",
            outcome,
        ]

    ch_client.insert(
        "loom.knowledge_schema_checks",
        [row(key, "define") for key in keys] + [row(key, "result", "drift") for key in drifted],
        column_names=[*_SEED_COLUMNS, "outcome"],
    )
    problem = f"The refund recipe is missing, note {uuid.uuid4().hex}."
    await asyncio.to_thread(team.call, "knowledge.reports.submit", kind="missing", problem=problem)
    listed = await asyncio.to_thread(team.call, "knowledge.schema_checks.list")
    assert listed["counts"] == {"total": 500, "by_state": {"drift": 50, "never_run": 450}}

    passes = await passes_of(team.org, monkeypatch)
    now = naive_utc_now()
    week, next_week = (reminder_rules.week_key(at) for at in (now, now + timedelta(days=7)))
    tag = f"worker.{reminder_pass.WORKER} {team.org}"
    (since,) = ch_client.query("SELECT now()").result_rows[0]
    started = time.monotonic()
    with query_tag(tag):
        done = await passes(now)
    took = time.monotonic() - started
    assert (done["namespaces"], done["posted"], done["failed"]) == (1, 1, 0), done
    (task,) = await asyncio.to_thread(reminders_of, team, inbox)
    expected = {"reports_open": 1, "schema_checks_failing": 50}
    assert {k: n for k, n in task["brief"]["waiting"].items() if n} == expected
    assert task["brief"]["week"] == week

    # What the pass read is checked before how long it took, so a slow run still says
    # whether the statement is the one designed.
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    statements = ch_client.query(
        "SELECT columns FROM system.query_log "
        "WHERE type = 'QueryFinish' AND is_initial_query "
        "AND has(tables, 'loom.knowledge_schema_checks') "
        "AND event_time >= {since:DateTime} AND startsWith(log_comment, {tag:String})",
        parameters={"since": since.replace(tzinfo=None, microsecond=0), "tag": tag},
    ).result_rows
    assert len(statements) == 1, "one statement on the check table for the pass"
    read = {column.rsplit(".", 1)[1] for (columns,) in statements for column in columns}
    assert "outcome" in read and not read & {"objects", "evidence"}, sorted(read)
    assert took < _PASS_BUDGET_S, took
    print("\nschema-check-reminder-load " + json.dumps({"pass_s": round(took, 2)}))

    # Eight passes at once in the next week. The first read of the checks fails: that
    # pass ends its turn there, and the open report alone must not post for it.
    attached, failed = checks_app.store.attached, []

    async def fail_once(org: str, namespace: str, cap: int) -> list[dict[str, Any]]:
        if not failed:
            failed.append(namespace)
            raise ConnectionError("the checks could not be read")
        return await attached(org, namespace, cap)

    monkeypatch.setattr(checks_app.store, "attached", fail_once)
    later = now + timedelta(days=7)
    ended = await asyncio.gather(*(passes(later) for _ in range(8)))
    assert failed == [team.ns]
    (broken,) = [e for e in ended if e["failed"]]
    assert (broken["failed"], broken["posted"], broken["cancelled"]) == (1, 0, 0), ended
    # Whatever the eight left undone, one more pass finishes.
    last = await passes(later)
    assert (last["failed"], last["busy"]) == (0, 0), last
    assert sum(e["posted"] for e in ended) + last["posted"] == 1, (ended, last)
    tasks = await asyncio.to_thread(reminders_of, team, inbox)
    (of_the_week,) = [t for t in tasks if t["brief"]["week"] == next_week]
    assert {k: n for k, n in of_the_week["brief"]["waiting"].items() if n} == expected
    assert of_the_week["status"] == "blocked"
    by_week = ch_client.query(
        "SELECT idempotency_key, uniqExact(task_id) FROM loom.tasks "
        "WHERE org = {org:String} AND kind = {kind:String} GROUP BY idempotency_key",
        parameters={"org": team.org, "kind": REMINDER_KIND},
    ).result_rows
    assert dict(by_week) == {
        reminder_rules.idempotency_key(team.ns, week): 1,
        reminder_rules.idempotency_key(team.ns, next_week): 1,
    }
