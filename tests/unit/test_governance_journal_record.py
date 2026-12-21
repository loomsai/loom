"""The governance outbox's write side: where a record goes, its body, its ids, and a
removal's record before its writes (`server/core/governance_journal.py`)."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from typing import Any

import pytest

from server.core import ch, governance_fields, governance_journal
from server.core.errors import GovernanceOutboxUnavailable
from server.core.governance_journal import Change
from server.core.logging_config import request_id_var
from server.core.paths import MIGRATIONS_DIR
from server.core.store import governance_outbox
from server.settings import settings


class Outbox:
    """The two stores' inserts and the block's writes, in the order they ran."""

    def __init__(self) -> None:
        self.log: list[tuple[str, Any]] = []
        self.fail: Exception | None = None

    async def insert_ch(self, rows: list[dict[str, Any]], *, ch: Any = None) -> None:
        if self.fail:
            raise self.fail
        self.log.append(("ch", [dict(r) for r in rows]))

    async def insert_pg(self, rows: list[dict[str, Any]], *, conn: Any) -> None:
        if self.fail:
            raise self.fail
        self.log.append(("pg" if conn is None else "pg_tx", [dict(r) for r in rows]))

    def rows(self) -> list[dict[str, Any]]:
        return [row for kind, rows in self.log if kind != "write" for row in rows]


@pytest.fixture
def outbox(monkeypatch) -> Outbox:
    fake = Outbox()
    monkeypatch.setattr(governance_outbox, "insert_ch", fake.insert_ch)
    monkeypatch.setattr(governance_outbox, "insert_pg", fake.insert_pg)
    governance_journal.FAILED.clear()
    governance_journal._WARNED.clear()
    return fake


def _stores(monkeypatch, *, objects: str, authority: str, explicit: str = "") -> None:
    monkeypatch.setattr(settings, "document_object_store", objects)
    monkeypatch.setattr(settings, "storage_authority", authority)
    monkeypatch.setattr(settings, "governance_journal_store", explicit)


@pytest.mark.parametrize(
    ("objects", "authority", "explicit", "store", "outbox_store"),
    [
        ("clickhouse", "clickhouse", "", None, None),
        ("s3", "clickhouse", "", "bucket", "clickhouse"),
        ("clickhouse", "postgres", "", "postgres", "postgres"),
        ("s3", "postgres", "", "bucket", "postgres"),
        ("s3", "postgres", "postgres", "postgres", "postgres"),
        ("s3", "clickhouse", "bucket", "bucket", "clickhouse"),
    ],
)
def test_where_records_go(monkeypatch, objects, authority, explicit, store, outbox_store):
    _stores(monkeypatch, objects=objects, authority=authority, explicit=explicit)
    assert governance_journal.store() == store
    assert governance_journal.outbox_store() == outbox_store


def _change(**kw: Any) -> Change:
    fields: dict[str, Any] = {
        "kind": "memory.delete",
        "effect": "restrictive",
        "org": "acme",
        "namespace": "ns",
        "filed_on": "namespace",
        "body": {"ids": ["m1"]},
    }
    return Change(**{**fields, **kw})


async def test_no_store_writes_nothing(monkeypatch, outbox):
    _stores(monkeypatch, objects="clickhouse", authority="clickhouse")
    assert await governance_journal.record(_change()) == []
    async with governance_journal.removal(
        "memory.delete", org="acme", namespace="ns", body={"ids": ["m1"]}
    ) as ids:
        # The write rule holds without a store: the block's inserts are quorum inserts.
        assert ch.quorum_writes_var.get() is True
    assert ids == []
    assert outbox.log == []


def test_canonical_body():
    assert governance_journal.canonical({"b": 1, "a": ["x", "é"]}) == '{"a":["x","é"],"b":1}'
    with pytest.raises(ValueError, match="content keys"):
        governance_journal.canonical({"outer": {"inner": {"content": "words"}}})
    with pytest.raises(ValueError, match="more than 500 items"):
        governance_journal.canonical({"ids": list(range(501))})
    with pytest.raises(ValueError, match="over 16384 bytes"):
        governance_journal.canonical({"ids": ["x" * 16_400]})
    assert len(governance_journal.canonical({"i": "x" * 16_376}).encode()) == 16_384


def test_a_lone_surrogate_is_stored_as_its_json_escape():
    """Half a UTF-16 pair has no UTF-8 form: a body holds it escaped, as it holds a control
    character, and it reads back as the same text."""
    body = {"key": {"jti": "\x00cutoff:ada\ud800"}}
    text = governance_journal.canonical(body)
    assert text == '{"key":{"jti":"\\u0000cutoff:ada\\ud800"}}'
    assert json.loads(text.encode()) == body
    assert governance_journal.text_field("pattern", "ada\udc00") == {"pattern": "ada\udc00"}
    assert governance_journal.text_field("pattern", "\udc00" * 4096) == {
        "pattern_sha256": hashlib.sha256(b"\xed\xb0\x80" * 4096).hexdigest(),
        "pattern_length": 4096,
    }


def test_paged_bodies_fit():
    digests = [uuid.uuid4().hex * 2 for _ in range(500)]  # 64 hex characters each
    bodies = governance_journal.paged("addresses", digests, doc="d")
    assert [len(b["addresses"]) for b in bodies] == [200, 200, 100]
    assert all(b["doc"] == "d" for b in bodies)
    for body in bodies:
        governance_journal.canonical(body)
    assert governance_journal.paged("ids", []) == [{"ids": []}]


def test_paged_bodies_of_long_names_fit():
    """Fails when a page of 200 names at the namespace length limit (128 characters) is
    cut by count alone: its body would be over BODY_MAX_BYTES, and the removal answers 500
    on every retry."""
    names = [f"{n:03d}" + "n" * 125 for n in range(200)]
    bodies = governance_journal.paged("namespaces", names, repo="acme/widgets")
    assert len(bodies) == 2
    assert [n for b in bodies for n in b["namespaces"]] == names
    for body in bodies:
        governance_journal.canonical(body)


async def test_record_ids(monkeypatch, outbox):
    _stores(monkeypatch, objects="s3", authority="clickhouse")
    token = request_id_var.set("req-1")
    try:
        widening = [_change(effect="widening"), _change(effect="widening")]
        first = await governance_journal.record(widening)
        again = await governance_journal.record(widening)
        assert first == again and first[0] != first[1]
        assert first[0] == str(uuid.uuid5(governance_journal.OUTBOX_NS, "req-1:memory.delete:0"))
        fresh = await governance_journal.record([_change(), _change()])
        assert len(set(fresh)) == 2 and not set(fresh) & set(first)
    finally:
        request_id_var.reset(token)
    row = outbox.rows()[-1]
    assert row["change_id"] == "req-1"
    assert json.loads(row["body"]) == {"ids": ["m1"]}
    assert (row["agent"], row["user_id"], row["session_id"]) == ("-", "-", "-")
    assert "committed_at" not in row


def test_the_outbox_migration_constant_names_its_file():
    """OUTBOX_MIGRATION names the migration that creates the outbox: a renumbered file
    fails here until the constant follows it."""
    made = [
        path.name
        for path in MIGRATIONS_DIR.glob("*.sql")
        if "CREATE TABLE IF NOT EXISTS loom.governance_outbox" in path.read_text(encoding="utf-8")
    ]
    assert made == [f"{governance_fields.OUTBOX_MIGRATION:03d}_governance_outbox.sql"]


def test_stable_record_ids_are_pinned():
    # Builds N-1 and N give one removal the same record id: a change to the namespace or
    # the key's form writes a second record for every erasure or org deletion a rolling
    # upgrade runs on both.
    assert governance_journal.OUTBOX_NS == uuid.UUID("5f0c2e3a-6d4b-5e7f-9a1b-2c3d4e5f6a7b")
    stable = governance_journal.stable_record_id
    assert stable("erasure", "e1") == "0661598a-1fe8-5a58-bfc4-befaeffacd97"


def test_a_long_free_text_value_is_recorded_by_its_hash():
    assert governance_journal.text_field("pattern", "secret") == {"pattern": "secret"}
    # Four bytes a character, or six as JSON for a control character: over the bound.
    for value in ("\U0001f600" * 4096, "\x01" * 700):
        body = governance_journal.text_field("pattern", value)
        assert body == {
            "pattern_sha256": hashlib.sha256(value.encode()).hexdigest(),
            "pattern_length": len(value),
        }
        governance_journal.canonical({"pattern_id": "p1", **body, "scope": "org"})


async def test_a_refused_write_is_one_retryable_error(monkeypatch, outbox, caplog):
    _stores(monkeypatch, objects="s3", authority="clickhouse")
    outbox.fail = ConnectionError("db-7.internal refused")
    with caplog.at_level(logging.WARNING, logger="server.core.governance_journal"):
        for _ in range(2):
            with pytest.raises(GovernanceOutboxUnavailable) as raised:
                await governance_journal.record(_change())
    detail = raised.value.to_detail()
    assert detail["code"] == "BACKEND_UNAVAILABLE"
    assert detail["message"] == (
        "The change was not made: its governance record could not be written. "
        "Retry; nothing changed."
    )
    assert detail["reason"] == "governance_outbox_unavailable"
    assert detail["retryable"] is True
    assert governance_journal.FAILED["restrictive"] == 2
    warned = [r.getMessage() for r in caplog.records]
    assert warned == ["governance outbox write refused for memory.delete: ConnectionError"]


async def test_removal_records_before_its_writes(monkeypatch, outbox):
    _stores(monkeypatch, objects="s3", authority="clickhouse")
    async with governance_journal.removal(
        "memory.delete", org="acme", namespace="ns", body={"ids": ["m1"]}, actor="u1"
    ) as ids:
        outbox.log.append(("write", governance_journal.scope_tables()))
    assert [kind for kind, _ in outbox.log] == ["ch", "write"]
    assert "loom.memory" in outbox.log[1][1]
    assert ids == [outbox.rows()[0]["record_id"]]
    assert outbox.rows()[0]["kind"] == "memory.delete"
    assert outbox.rows()[0]["actor"] == "u1"
    assert governance_journal.scope_tables() == frozenset()


async def test_a_refused_record_removes_nothing(monkeypatch, outbox):
    _stores(monkeypatch, objects="s3", authority="clickhouse")
    outbox.fail = OSError("down")
    ran = False
    with pytest.raises(GovernanceOutboxUnavailable):
        async with governance_journal.removal(
            "memory.delete", org="acme", namespace="ns", body={"ids": ["m1"]}
        ):
            ran = True
    assert not ran


async def test_postgres_held_removal_commits_its_record(monkeypatch, outbox):
    _stores(monkeypatch, objects="clickhouse", authority="postgres")
    conn = object()
    async with governance_journal.removal(
        "memory.delete", org="acme", namespace="ns", body={"ids": ["m1"]}, in_pg_commit=True
    ) as ids:
        assert outbox.log == []  # deferred to the head's transaction
        await governance_journal.commit_pending(conn)
    assert [kind for kind, _ in outbox.log] == ["pg_tx"]
    assert ids == [outbox.rows()[0]["record_id"]]


async def test_postgres_held_removal_with_no_commit_records_on_the_way_out(monkeypatch, outbox):
    _stores(monkeypatch, objects="clickhouse", authority="postgres")
    async with governance_journal.removal(
        "memory.delete", org="acme", namespace="ns", body={"ids": ["m1"]}, in_pg_commit=True
    ) as ids:
        pass
    assert [kind for kind, _ in outbox.log] == ["pg"]
    assert ids == [outbox.rows()[0]["record_id"]]


async def test_a_failed_block_still_writes_its_record(monkeypatch, outbox):
    _stores(monkeypatch, objects="clickhouse", authority="postgres")
    with pytest.raises(RuntimeError, match="after commit"):
        async with governance_journal.removal(
            "memory.delete", org="acme", namespace="ns", body={"ids": ["m1"]}, in_pg_commit=True
        ):
            await governance_journal.commit_pending(object())
            raise RuntimeError("after commit")
    # Written in the transaction, and again after it: the transaction may have rolled back.
    assert [kind for kind, _ in outbox.log] == ["pg_tx", "pg"]
    assert len({r["record_id"] for r in outbox.rows()}) == 1


async def test_a_write_before_the_head_commit_records_first(monkeypatch, outbox):
    """Fails when a Postgres-held removal that writes before its head commit, or makes
    none, writes its record after that write, or writes it again at a later commit or on
    the way out."""
    _stores(monkeypatch, objects="clickhouse", authority="postgres")
    with pytest.raises(KeyError):
        async with governance_journal.removal(
            "knowledge.delete", org="acme", namespace="ns", body={"ids": ["d1"]}, in_pg_commit=True
        ) as ids:
            await governance_journal.record_pending()
            outbox.log.append(("write", None))
            await governance_journal.commit_pending(object())
            raise KeyError("after the write")
    assert [kind for kind, _ in outbox.log] == ["pg", "write"]
    assert ids == [outbox.rows()[0]["record_id"]]


async def test_a_refused_first_record_writes_none_on_the_way_out(monkeypatch, outbox):
    """Fails when a removal whose record, written before its first write, was refused
    writes it on the way out: nothing was removed."""
    _stores(monkeypatch, objects="clickhouse", authority="postgres")
    outbox.fail = OSError("down")
    with pytest.raises(GovernanceOutboxUnavailable):
        async with governance_journal.removal(
            "knowledge.delete", org="acme", namespace="ns", body={"ids": ["d1"]}, in_pg_commit=True
        ):
            await governance_journal.record_pending()
    # No second attempt on the way out, which would count as a record left unwritten.
    assert outbox.log == []
    assert governance_journal.FAILED["removal_after_error"] == 0


async def test_the_block_error_wins_over_a_failed_record(monkeypatch, outbox, caplog):
    _stores(monkeypatch, objects="clickhouse", authority="postgres")
    outbox.fail = OSError("down")
    with caplog.at_level(logging.ERROR, logger="server.core.governance_journal"):
        with pytest.raises(KeyError):
            async with governance_journal.removal(
                "memory.delete",
                org="acme",
                namespace="ns",
                body={"ids": ["m1"]},
                in_pg_commit=True,
            ):
                raise KeyError("the block's own")
    assert governance_journal.FAILED["removal_after_error"] == 1
    assert len([r for r in caplog.records if r.levelno == logging.ERROR]) == 1


async def test_a_completed_block_raises_a_failed_record(monkeypatch, outbox):
    _stores(monkeypatch, objects="clickhouse", authority="postgres")
    outbox.fail = OSError("down")
    with pytest.raises(GovernanceOutboxUnavailable):
        async with governance_journal.removal(
            "memory.delete", org="acme", namespace="ns", body={"ids": ["m1"]}, in_pg_commit=True
        ):
            pass


async def test_paged_removal_writes_a_record_per_page(monkeypatch, outbox):
    _stores(monkeypatch, objects="s3", authority="clickhouse")
    bodies = governance_journal.paged("addresses", [f"{n:064x}" for n in range(450)])
    async with governance_journal.removal(
        "knowledge.bulk_delete", org="acme", namespace="ns", body=bodies
    ) as ids:
        pass
    assert len(ids) == 3
    assert [len(json.loads(r["body"])["addresses"]) for r in outbox.rows()] == [200, 200, 50]


def test_path_kinds():
    with pytest.raises(ValueError, match="not a recording removal"):
        governance_journal.removal_change("memory.move", org="o", namespace="n", body={})
    with pytest.raises(ValueError, match="use removal"):
        with governance_journal.not_journalled("memory.delete"):
            pass
    with governance_journal.not_journalled("conversation.delete"):
        assert "loom.conversations" in governance_journal.scope_tables()
    with governance_journal.journalled_by("erasure.request"):
        assert governance_journal.scope_tables() == {governance_journal.ALL}
        assert ch.quorum_writes_var.get() is True
