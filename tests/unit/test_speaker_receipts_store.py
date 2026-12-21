"""A person erasure's statements over the receipt stores and the ledger, on real tables
in clickhouse-local: the values it resolves the person's spellings from, the delete of
both receipt stores, the scrub of both ledger streams and the person's spend rollup rows,
and the census that then counts nothing. Scoped to the namespaces it is given.

A defect these fail on: another person's value read back, a value whose fold the
statement cannot make left out, a row outside the namespaces touched, a store or stream
left out, a receipt or a ledger row left naming the person as the end user or the subject a
trusted caller acted for, a ledger row left naming them as the audience, a scrub that
rewrites the trusted caller or a bot, a census that still counts what the step removed,
a census that counts a row stamped after the second the erasure was recorded in (a person
still being served adds them), a spelling that only the spend rollup still holds not
found again, or a statement sent with no spelling to bind.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.scopes import ERASED
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_ledgers, steps_memory
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

SP = ["unmapped:u0acme42", "fay@example.com"]
# Fay's identifiers as her stored scope holds them.
FAY = {
    "emails": [person_hash("acme", "email", "fay@example.com")],
    "slack_ids": [person_hash("acme", "slack_id", "U0ACME42")],
}


def _receipt(table: str, key: str, namespace: str, **cols: str) -> str:
    names = ", ".join(["org", "namespace", "kind", "item_key", "operation", *cols])
    values = ", ".join(
        [f"'{v}'" for v in ("acme", namespace, "memory", key, "memory.search")]
        + [v if v.startswith("[") else f"'{v}'" for v in cols.values()]
    )
    return f"INSERT INTO loom.{table} ({names}) VALUES ({values})"


def _event(table: str, key: str, namespace: str, user_id: str, subject: str, *more: str) -> str:
    """A ledger row; `more` is its (impersonated_by, audience, kind)."""
    by, audience, kind = (*more, "", "", "request")[:3]
    return (
        f"INSERT INTO loom.{table} (org, namespace, agent, operation, memory_key, user_id,"
        " subject, impersonated_by, audience, kind) VALUES ('acme',"
        f" '{namespace}', '-', 'memory.search', '{key}', '{user_id}', '{subject}', '{by}',"
        f" '{audience}', '{kind}')"
    )


TABLES = (
    "read_receipts",
    "read_receipts_private",
    "agent_events",
    "agent_events_private",
    "agent_spend_hourly",
)


def _spend(*rows: tuple[str, str, str]) -> str:
    """Spend rollup rows of (namespace, scope, user_id)."""
    values = ", ".join(
        f"('acme', '{ns}', '{scope}', '{user}', '', toStartOfHour(now()), 0.5, now64(3))"
        for ns, scope, user in rows
    )
    return (
        "INSERT INTO loom.agent_spend_hourly (org, namespace, scope, user_id, operation, hour,"
        f" cost_usd, ingested_hwm) VALUES {values}"
    )


@pytest.fixture
def ch(tmp_path: Path) -> KeptCH:
    client = KeptCH(tmp_path, *(ddl(t) for t in TABLES))
    client.create(
        _receipt("read_receipts", "f", "a", person="unmapped:U0ACME42", actor="tc"),
        # A trusted caller's call acting for Fay: its receipt names her as the subject only.
        _receipt("read_receipts", "f-acted-for", "a", actor="FAY@example.com"),
        _receipt("read_receipts", "f-elsewhere", "b", person="unmapped:U0ACME42", actor="tc"),
        _receipt("read_receipts", "f-with-user", "a", person="unmapped:U0ACME42", user_id="e"),
        # A bot's read that names Fay as its end user.
        _receipt("read_receipts", "f-end-user", "a", user_id="FAY@EXAMPLE.COM", actor="sa:bot"),
        _receipt("read_receipts_private", "f", "m-7f3a", audience="['user:unmapped:U0ACME42']"),
        _receipt("read_receipts", "other", "a", person="unmapped:U0OTHER", actor="tc"),
        _receipt("read_receipts", "named", "a", audience="['user:dee@example.com']"),
        _event("agent_events", "f", "a", "unmapped:U0ACME42", "tc"),
        _event("agent_events_private", "f", "m-7f3a", "unmapped:U0ACME42", "tc"),
        _event("agent_events", "f-elsewhere", "b", "unmapped:U0ACME42", "tc"),
        _event("agent_events", "user", "a", "u-123", "human:ana"),
        # A trusted caller acting for Fay, its deferred verdict, and a digest that reached her.
        _event("agent_events", "acting-for", "a", "-", "Fay@Example.com", "tc"),
        _event("agent_events", "verdict", "a", "-", "fay@example.com", "", "", "verdict"),
        _event("agent_events", "digest", "a", "-", "sa:digest", "", "user:fay@example.com"),
        _spend(("a", "u", "unmapped:U0ACME42"), ("b", "u", "unmapped:U0ACME42")),
    )
    return client


async def test_the_values_are_the_persons_of_each_role(ch: KeptCH) -> None:
    got = await steps_ledgers.speaker_values("acme", ["a", "m-7f3a"], **FAY, ch=ch)  # type: ignore[arg-type]
    # A plain user id, caller or bot is no one's address or unmapped id, and another
    # person's address or unmapped id hashes to none of Fay's: not read.
    assert got == [
        "FAY@EXAMPLE.COM",
        "FAY@example.com",
        "Fay@Example.com",
        "fay@example.com",
        "unmapped:U0ACME42",
        "user:fay@example.com",
        "user:unmapped:U0ACME42",
    ]


async def test_a_value_beyond_printable_ascii_comes_back_for_the_caller_to_fold(
    tmp_path: Path,
) -> None:
    """The statement folds printable ASCII as the scope's hashes were folded; any other
    value, which a Unicode fold or a strip may make the person's, is the caller's to
    check."""
    client = KeptCH(tmp_path, *(ddl(t) for t in TABLES))
    client.create(
        _receipt("read_receipts", "padded", "a", person="unmapped:U0ACME42 "),
        _receipt("read_receipts", "accent", "a", person="unmapped:Ü0OTHER"),
        _receipt("read_receipts", "other", "a", person="unmapped:U0OTHER"),
        _receipt("read_receipts", "named", "a", audience="['user:dee@example.com']"),
    )
    got = await steps_ledgers.speaker_values("acme", ["a"], **FAY, ch=client)  # type: ignore[arg-type]
    assert got == ["unmapped:U0ACME42 ", "unmapped:Ü0OTHER"]


async def test_the_step_takes_the_persons_rows_of_its_namespaces_only(
    ch: KeptCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(steps_memory, "_wait_refresh", nothing)
    # KeptCH runs each mutation synchronously: nothing is left to wait for.
    monkeypatch.setattr(erasure_mutations, "wait_for_mutation", nothing)
    ns = ["a", "m-7f3a"]
    before = await steps_ledgers.count_speaker_rows("acme", ns, SP, ch=ch)  # type: ignore[arg-type]
    assert before == {
        "loom.read_receipts": 3,
        "loom.read_receipts_private": 1,
        "loom.agent_events": 4,
        "loom.agent_events_private": 1,
        "loom.agent_spend_hourly": 1,
    }
    assert await steps_ledgers.delete_speaker_receipts("acme", ns, SP, ch=ch) == 4  # type: ignore[arg-type]
    assert await steps_memory.scrub_speaker_events("acme", ns, SP, ch=ch) == 6  # type: ignore[arg-type]
    assert await steps_ledgers.count_speaker_rows("acme", ns, SP, ch=ch) == {}  # type: ignore[arg-type]
    kept = await ch.query_all("SELECT item_key FROM loom.read_receipts ORDER BY item_key")
    assert [r["item_key"] for r in kept] == ["f-elsewhere", "f-with-user", "named", "other"]
    events = await ch.query_all(
        "SELECT memory_key, user_id, subject, audience FROM loom.agent_events"
        " ORDER BY memory_key, user_id, subject, audience"
    )
    # The row stays for cost; each column that named the person and what the row pointed
    # at are scrubbed, and a column naming the trusted caller or a bot keeps it.
    assert [tuple(r.values()) for r in events] == [
        (ERASED, "-", ERASED, ""),
        (ERASED, "-", ERASED, ""),
        (ERASED, "-", "sa:digest", ERASED),
        (ERASED, ERASED, "tc", ""),
        ("f-elsewhere", "unmapped:U0ACME42", "tc", ""),
        ("user", "u-123", "human:ana", ""),
    ]
    spend = await ch.query_all("SELECT namespace FROM loom.agent_spend_hourly")
    assert [r["namespace"] for r in spend] == ["b"]


async def test_a_spelling_only_the_spend_rollup_still_holds_is_found(tmp_path: Path) -> None:
    """The step scrubs the ledger before it deletes the spend rows: when that delete
    failed, its rerun reads the person's spelling from the rows it left."""
    client = KeptCH(tmp_path, *(ddl(t) for t in TABLES))
    client.create(
        _spend(
            ("a", "u", "unmapped:U0ACME42"),
            ("a", "u", "u-123"),
            ("a", "n", ""),
            ("b", "u", "fay@example.com"),
        )
    )
    got = await steps_ledgers.speaker_values("acme", ["a"], **FAY, ch=client)  # type: ignore[arg-type]
    assert got == ["unmapped:U0ACME42"]


async def test_the_census_counts_rows_stamped_up_to_the_recorded_second(tmp_path: Path) -> None:
    """A person still being served after the step adds receipts, ledger rows and rollup
    rows: the census counts those stamped up to the second the erasure was recorded in,
    that second included, and none stamped later."""
    # Recent, as the rollup's own TTL drops a row two days after its watermark.
    recorded = datetime.now(UTC).replace(microsecond=250000)
    client = KeptCH(tmp_path, *(ddl(t) for t in TABLES))
    for at in (recorded.replace(microsecond=900000), recorded + timedelta(seconds=1)):
        stamp = f"{at:%Y-%m-%d %H:%M:%S}"
        client.create(
            *(
                _receipt(t, stamp, "a", person="unmapped:U0ACME42", actor="tc", ts=stamp)
                for t in ("read_receipts", "read_receipts_private")
            ),
            *(
                f"INSERT INTO {t} (ts, org, namespace, agent, operation, user_id, subject)"
                f" VALUES ('{at:%Y-%m-%d %H:%M:%S.%f}', 'acme', 'a', '-', 'memory.search',"
                " 'unmapped:U0ACME42', 'tc')"
                for t in steps_memory.EVENT_TABLES
            ),
            # Its own operation, so the two rollup rows never share a key.
            "INSERT INTO loom.agent_spend_hourly (org, namespace, scope, user_id, operation,"
            f" hour, cost_usd, ingested_hwm) VALUES ('acme', 'a', 'u', 'unmapped:U0ACME42',"
            f" '{stamp}', toStartOfHour(now()), 0.5, '{at:%Y-%m-%d %H:%M:%S.%f}')",
        )
    with erasure_mutations.recorded_scope(recorded):
        got = await steps_ledgers.count_speaker_rows("acme", ["a"], SP, ch=client)  # type: ignore[arg-type]
    assert got == {f"loom.{t}": 1 for t in TABLES}


class _Recording:
    def __init__(self) -> None:
        self.sent: list[str] = []

    async def query_one(self, sql: str, params: Any = None) -> Any:
        self.sent.append(sql)
        return {"n": 1}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.sent.append(sql)
        return []

    async def execute(self, sql: str, params: Any = None) -> None:
        self.sent.append(sql)


@pytest.mark.parametrize(("namespaces", "spellings"), [(["a"], []), ([], SP)])
async def test_nothing_to_bind_sends_nothing(namespaces: list[str], spellings: list[str]) -> None:
    rec = _Recording()
    for step in (
        steps_ledgers.delete_speaker_receipts,
        steps_memory.scrub_speaker_events,
        steps_ledgers.count_speaker_rows,
    ):
        await step("acme", namespaces, spellings, ch=rec)  # type: ignore[operator]
    if not namespaces:
        await steps_ledgers.speaker_values("acme", namespaces, **FAY, ch=rec)  # type: ignore[arg-type]
    assert rec.sent == []


async def test_a_person_with_no_address_or_chat_id_reads_no_value() -> None:
    """A person found only by a transcript name has no identifier a receipt holds."""
    rec = _Recording()
    got = await steps_ledgers.speaker_values("acme", ["a"], emails=[], slack_ids=[], ch=rec)  # type: ignore[arg-type]
    assert got == [] and rec.sent == []
