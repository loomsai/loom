"""Which receipts and ledger rows an erasure takes, over real rows in clickhouse-local.

A user erasure (`RECEIPT_READER`) takes every receipt naming the user as the end user,
the token's subject, the person read for or a `user:` audience member, in any case. A
person erasure (`SPEAKER_RECEIPT_SQL`, `SPEAKER_EVENT_SQL`) takes a row that names the
person by an identifier that is no Loom user id, as the person read for or in the
audience, and names no Loom user id in any role; an unmapped person's row skips its
caller (`actor`, `subject`), which is a trusted deployment integration.

On a receipt the person read for is `person`, the end user the read ran as (`user_id`),
or the subject a trusted caller acted for (`actor`), which is all a receipt of such a
call names: no `person`, no audience. In the ledger it is the end user (`user_id`), the
subject a trusted caller acted for, on the request's row and on its deferred verdict
row, or the audience.

A defect these fail on: a person erasure that deletes a row naming another Loom user, or
that leaves a receipt naming the person only as the end user or the subject acted for,
beside the ledger row of the same call it scrubs, or a ledger row naming them as that
subject or the audience; a user erasure that misses a person or audience match, or
matches a `group:` entry.
"""

from __future__ import annotations

import pytest

from server.erasure.store.predicates import (
    RECEIPT_READER,
    SPEAKER_EVENT_SQL,
    SPEAKER_RECEIPT_SQL,
)
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

TABLES = ("read_receipts", "read_receipts_private")
F_EMAIL = "f@example.com"
SP = ["unmapped:u1", F_EMAIL]  # the person's spellings, lower-cased as the step binds them
E = "e@example.com"  # another Loom user


def _receipt(table: str, key: str, **cols: object) -> str:
    values = {"org": "acme", "namespace": "a", "kind": "memory", "operation": "memory.search"}
    values.update({k: v for k, v in cols.items()})
    names = ["item_key", *values]
    rendered = [f"'{key}'"] + [
        "[" + ", ".join(f"'{x}'" for x in v) + "]" if isinstance(v, list) else f"'{v}'"
        for v in values.values()
    ]
    return f"INSERT INTO loom.{table} ({', '.join(names)}) VALUES ({', '.join(rendered)})"


# key -> the row's naming columns
DELETED = {
    "unmapped-person": {"person": "unmapped:U1", "actor": "tc", "user_id": "-"},
    # as the server writes it for a call that names no user: the person is its user too
    "unmapped-person-user": {"person": "unmapped:U1", "actor": "tc", "user_id": "unmapped:U1"},
    "unmapped-audience": {"audience": ["user:unmapped:U1"], "actor": "sa:helper"},
    "acting-for": {
        "actor": "F@Example.com",
        "person": "f@EXAMPLE.com",
        "audience": ["user:F@example.com"],
    },
    "audience-only": {"audience": ["user:f@example.com"], "actor": "sa:helper"},
    "bare-audience": {"audience": ["f@example.com"], "actor": ""},
    # a receipt as a trusted caller's acting-for call writes it: the subject alone
    "acting-for-subject": {"actor": "F@example.com", "person": "", "audience": []},
    # a bot's read that names the person as its end user, as the ledger's "end-user" row
    "end-user": {"user_id": "F@Example.com", "actor": "sa:helper"},
}
KEPT = {
    "other-user-id": {"person": "unmapped:U1", "actor": "tc", "user_id": E},
    "other-person": {"audience": ["user:f@example.com"], "actor": "sa:helper", "person": E},
    "other-actor": {"person": F_EMAIL, "actor": E},
    "other-audience": {"audience": ["user:f@example.com", f"user:{E}"], "actor": "sa:helper"},
    "only-e": {"person": E, "actor": E, "user_id": E},
    "acting-for-other-user": {"actor": F_EMAIL, "user_id": E},
    "end-user-other-person": {"user_id": F_EMAIL, "actor": "sa:helper", "person": E},
    "end-user-other-actor": {"user_id": F_EMAIL, "actor": E},
}


@pytest.mark.parametrize("table", TABLES)
def test_a_person_erasure_takes_rows_that_name_no_loom_user(table: str) -> None:
    rows = [_receipt(table, k, **c) for k, c in {**DELETED, **KEPT}.items()]
    got = run(
        [ddl(table), *rows],
        f"SELECT item_key FROM loom.{table} WHERE org = 'acme' AND {SPEAKER_RECEIPT_SQL}"
        " ORDER BY item_key",
        {"sp": SP},
    )
    assert [r["item_key"] for r in got] == sorted(DELETED)


# key -> (user_id, subject, impersonated_by, audience, kind) of a ledger row
EVENTS_TAKEN = {
    # a trusted caller acting as itself for an unmapped person
    "unmapped": ("unmapped:U1", "tc", "", "", "request"),
    # a trusted caller acting for the person's address: the effective subject is theirs
    "acting-for": ("-", "F@Example.com", "tc", "", "request"),
    # that call's deferred consistency verdict, which records no impersonation
    "verdict": ("-", F_EMAIL, "", "", "verdict"),
    "end-user": (F_EMAIL, "sa:helper", "", "", "request"),
    "audience": ("-", "sa:digest", "", "user:F@example.com", "request"),
}
EVENTS_KEPT = {
    "other-subject": (F_EMAIL, E, "", "", "request"),
    "acting-for-other-user": (E, F_EMAIL, "tc", "", "request"),
    "other-audience": ("unmapped:U1", "tc", "", f"user:{E}", "request"),
    "audience-caller": ("-", "tc", "", "user:f@example.com", "request"),
    "someone-else": ("unmapped:U2", "tc", "", "", "request"),
}


def test_the_ledger_form_takes_each_column_naming_the_person_and_no_loom_user() -> None:
    def event(key: str, user_id: str, subject: str, by: str, audience: str, kind: str) -> str:
        return (
            "INSERT INTO loom.agent_events (org, namespace, agent, operation, memory_key,"
            " user_id, subject, impersonated_by, audience, kind) VALUES ('acme', 'a', '-',"
            f" 'memory.search', '{key}', '{user_id}', '{subject}', '{by}', '{audience}',"
            f" '{kind}')"
        )

    got = run(
        [ddl("agent_events"), *(event(k, *c) for k, c in {**EVENTS_TAKEN, **EVENTS_KEPT}.items())],
        f"SELECT memory_key FROM loom.agent_events WHERE org = 'acme' AND {SPEAKER_EVENT_SQL}"
        " ORDER BY memory_key",
        {"sp": SP},
    )
    assert [r["memory_key"] for r in got] == sorted(EVENTS_TAKEN)


@pytest.mark.parametrize("table", TABLES)
def test_a_user_erasure_takes_each_role_in_any_case_and_no_group(table: str) -> None:
    rows = [
        _receipt(table, "user-id", user_id="Ana@Acme.com"),
        _receipt(table, "actor", actor="ANA@acme.com"),
        _receipt(table, "person", person="ana@ACME.com"),
        _receipt(table, "audience", audience=["user:Ana@acme.com"]),
        _receipt(table, "group", audience=["group:ana@acme.com"]),
        _receipt(table, "other", user_id="ben@acme.com", actor="ben@acme.com"),
    ]
    got = run(
        [ddl(table), *rows],
        f"SELECT item_key FROM loom.{table} WHERE org = 'acme' AND {RECEIPT_READER}"
        " ORDER BY item_key",
        {"spellings": ["ana@acme.com"]},
    )
    assert [r["item_key"] for r in got] == ["actor", "audience", "person", "user-id"]
