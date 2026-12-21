"""The idempotency cache replays only to the caller who caused the answer.

`server.core.idempotency` covers every branch: the row key is scoped to (org,
subject, operation, client key); a stored answer replays only under that
exact scope and body; a changed body under the same key is a conflict; an
expired row is a miss. A keyed call fails closed: a stored answer that cannot be
read, or an in-progress claim that cannot be taken, refuses it with a retryable 503
before the handler runs. A failed write of the answer after the handler is a no-op:
the write has applied.

The table is faked as a dict with the row semantics `check` reads.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel, Field

import server.core.idempotency as idem
from server.core.errors import BackendUnavailableError
from server.operations.base import CREDENTIAL


class _Table:
    """`loom.idempotency` as the client sees it: one row per key, last write
    wins (ReplacingMergeTree under FINAL)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.fail_reads = False
        self.fail_writes = False

    async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
        assert "FINAL" in sql and "idempotency_key = {k:String}" in sql
        if self.fail_reads:
            raise ConnectionError("replica down")
        return self.rows.get(params["k"])

    async def insert(self, table: str, rows: list[dict[str, Any]], **_k: Any) -> None:
        assert table == "loom.idempotency"
        if self.fail_writes:
            raise ConnectionError("replica down")
        for r in rows:
            self.rows[r["idempotency_key"]] = dict(r)


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    t = _Table()
    monkeypatch.setattr(idem, "get_client", lambda: t)
    return t


def _key(org: str = "acme", subject: str = "alice", op: str = "memory.set", k: str = "k1") -> str:
    return idem.scoped_key(k, org=org, subject=subject, operation=op)


BODY = {"org": "acme", "namespace": "team", "memory_key": "a", "value": "x"}


async def _store(
    key: str,
    body: dict[str, Any] = BODY,
    response: Any = None,
    *,
    org: str = "acme",
    subject: str = "alice",
    row_namespace: str = "",
    handler_checks: dict[str, str] | None = None,
) -> None:
    await idem.store(
        key,
        idem.hash_body(body),
        "memory.set",
        200,
        {"version": 1} if response is None else response,
        {"X-Request-Id": "r1"},
        org=org,
        subject=subject,
        row_namespace=row_namespace,
        handler_checks=handler_checks or {},
    )


# ------------------------------------------------------------------ scoping


def test_the_row_key_differs_for_every_scope_component() -> None:
    keys = {
        _key(),
        _key(org="rival"),
        _key(subject="bob"),
        _key(op="memory.delete"),
        _key(k="k2"),
    }
    assert len(keys) == 5
    assert all(len(k) == 64 for k in keys)  # fixed-width ORDER BY column


def test_the_key_components_cannot_be_shifted_into_each_other() -> None:
    assert _key(org="a\x1fb", subject="c") != _key(org="a", subject="b\x1fc")


async def test_the_same_caller_and_body_replay_the_stored_answer(table: _Table) -> None:
    await _store(_key())
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.conflict is False and got.hit is not None
    assert (got.hit.status_code, got.hit.body, got.hit.headers) == (
        200,
        {"version": 1},
        {"X-Request-Id": "r1"},
    )


@pytest.mark.parametrize("recorded", ["team", "-", ""])
async def test_the_stored_answer_returns_the_namespace_it_records(
    table: _Table, recorded: str
) -> None:
    """Fails when the namespace an answer is stored with is not the one its read returns:
    a name, "-" for a call admitted on no namespace, or "" for a row that records none."""
    await _store(_key(), row_namespace=recorded)
    assert table.rows[_key()]["row_namespace"] == recorded
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.row_namespace == recorded


@pytest.mark.parametrize("recorded", [{"team": "ADMIN", "other": "VIEWER"}, {}])
async def test_the_stored_answer_returns_the_checks_it_records(
    table: _Table, recorded: dict[str, str]
) -> None:
    """Fails when the checks an answer is stored with (namespace to role name) are not
    the ones its read returns, or when a row that records none reads as anything but
    none."""
    await _store(_key(), handler_checks=recorded)
    assert table.rows[_key()]["handler_checks"] == recorded
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.handler_checks == recorded


@pytest.mark.parametrize(
    "other",
    [
        {"org": "rival"},
        {"subject": "bob"},
        {"op": "memory.delete"},
        {"k": "k2"},
    ],
    ids=["another org", "another subject", "another op", "another client key"],
)
async def test_nobody_else_is_replayed_another_callers_answer(
    table: _Table, other: dict[str, str]
) -> None:
    await _store(_key())
    got = await idem.check(_key(**other), idem.hash_body(BODY))
    assert got == idem.CacheResult(hit=None, conflict=False)


async def test_the_same_key_for_another_namespace_is_a_conflict_not_a_replay(
    table: _Table,
) -> None:
    """The namespace is in the body, not the key: reusing a key for a call
    into another namespace is refused, never answered with the first call's
    result."""
    await _store(_key())
    got = await idem.check(_key(), idem.hash_body({**BODY, "namespace": "other"}))
    assert got == idem.CacheResult(hit=None, conflict=True)


async def test_a_different_body_under_the_same_key_is_a_conflict(table: _Table) -> None:
    await _store(_key())
    got = await idem.check(_key(), idem.hash_body({**BODY, "value": "y"}))
    assert got.hit is None and got.conflict is True


# ------------------------------------------------------------------ lifetime


async def test_an_expired_row_is_a_miss_even_with_a_conflicting_body(table: _Table) -> None:
    await _store(_key())
    table.rows[_key()]["expires_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=1)
    assert await idem.check(_key(), idem.hash_body(BODY)) == idem.CacheResult(None, False)
    assert await idem.check(_key(), idem.hash_body({"other": 1})) == idem.CacheResult(None, False)


async def test_a_stored_row_lives_for_the_ttl(table: _Table) -> None:
    before = datetime.now(UTC).replace(tzinfo=None)
    await _store(_key())
    row = table.rows[_key()]
    assert row["expires_at"] - row["created_at"] == idem.TTL
    assert before <= row["created_at"] <= datetime.now(UTC).replace(tzinfo=None)


async def test_an_unreadable_expiry_does_not_expire_the_row(table: _Table) -> None:
    await _store(_key())
    table.rows[_key()]["expires_at"] = None
    assert (await idem.check(_key(), idem.hash_body(BODY))).hit is not None


async def test_a_miss_on_an_unknown_key(table: _Table) -> None:
    assert await idem.check(_key(), idem.hash_body(BODY)) == idem.CacheResult(None, False)


# ------------------------------------------------------------------ stored shapes


async def test_bytes_columns_and_empty_bodies_decode(table: _Table) -> None:
    await _store(_key())
    row = table.rows[_key()]
    row["body_hash"] = row["body_hash"].encode("utf-8")
    row["response_body"] = ""
    row["response_headers"] = None
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.body is None and got.hit.headers == {}


async def test_non_dict_answers_round_trip(table: _Table) -> None:
    await _store(_key(), response=[1, "two"])
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.body == [1, "two"]


# ------------------------------------------------------------------ fail closed


async def test_a_failed_read_refuses_the_call_as_retryable(
    table: _Table, caplog: pytest.LogCaptureFixture
) -> None:
    await _store(_key())
    table.fail_reads = True
    with (
        caplog.at_level(logging.WARNING, logger="server.core.idempotency"),
        pytest.raises(BackendUnavailableError) as refused,
    ):
        await idem.check(_key(), idem.hash_body(BODY))
    assert refused.value.status_code == 503 and refused.value.extra["retryable"] is True
    assert refused.value.extra["retry_after_s"] == 1
    # the error's type, never its text: the message may quote a stored answer
    assert any("ConnectionError" in r.getMessage() for r in caplog.records)
    assert not any("replica down" in r.getMessage() for r in caplog.records)


async def test_a_claim_the_lease_store_cannot_take_refuses_the_call(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import leases, request_tail

    async def _take(*_a: Any, **_k: Any) -> Any:
        raise leases.LeaseUnavailable("lease store down")

    monkeypatch.setattr(request_tail, "active", lambda: True)
    monkeypatch.setattr(leases, "take", _take)
    with pytest.raises(BackendUnavailableError) as refused:
        await idem.check(_key(), idem.hash_body(BODY))
    assert refused.value.code == "BACKEND_UNAVAILABLE" and refused.value.extra["retryable"]
    assert refused.value.extra["reason"] == "idempotency_unavailable"


async def test_a_stored_answer_or_a_conflict_needs_no_claim(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A hit and another body under the key run no handler: a lease store that cannot
    answer refuses only a miss."""
    from server.core import leases, request_tail

    async def _take(*_a: Any, **_k: Any) -> Any:
        raise leases.LeaseUnavailable("lease store down")

    await _store(_key())
    monkeypatch.setattr(request_tail, "active", lambda: True)
    monkeypatch.setattr(leases, "take", _take)
    got = await idem.check(_key(), idem.hash_body(BODY))
    assert got.hit is not None and got.hit.body == {"version": 1}
    other = await idem.check(_key(), idem.hash_body({**BODY, "value": "y"}))
    assert other == idem.CacheResult(hit=None, conflict=True)
    with pytest.raises(BackendUnavailableError):
        await idem.check(_key(k="k2"), idem.hash_body(BODY))


async def test_a_postgres_that_cannot_answer_refuses_the_call_as_the_store_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the key's row lives in Postgres: one that cannot
    answer refuses the keyed call as `check` does, so a client resends it with its key."""
    from contextlib import asynccontextmanager

    from server.core import pg

    @asynccontextmanager
    async def _down() -> Any:
        raise pg.PostgresUnavailableError("could not connect")
        yield

    monkeypatch.setattr(pg, "transaction", _down)
    owner = idem.Scope(key=_key(), org="acme", subject="alice")
    with pytest.raises(BackendUnavailableError) as refused:
        await idem.check_owned(owner, "memory.update", idem.hash_body(BODY))
    assert refused.value.status_code == 503 and refused.value.extra["retryable"] is True
    assert refused.value.extra["reason"] == "idempotency_unavailable"


async def test_a_failed_write_never_raises_and_stores_nothing(
    table: _Table, caplog: pytest.LogCaptureFixture
) -> None:
    table.fail_writes = True
    before = idem.outcomes().get(("memory.set", "store_failed"), 0)
    with caplog.at_level(logging.ERROR, logger="server.core.idempotency"):
        await _store(_key())
    assert table.rows == {}
    assert any("idempotency.store failed" in r.getMessage() for r in caplog.records)
    assert idem.outcomes()[("memory.set", "store_failed")] == before + 1


# ------------------------------------------------------------------ the body hash


class _In(BaseModel):
    org: str
    namespace: str
    run_id: str = "-"
    tags: list[str] = []


def test_the_body_hash_ignores_key_order_and_treats_none_as_empty() -> None:
    assert idem.hash_body({"a": 1, "b": 2}) == idem.hash_body({"b": 2, "a": 1})
    assert idem.hash_body(None) == idem.hash_body({})
    assert idem.hash_body({"a": 1}) != idem.hash_body({"a": 2})


def test_the_request_hash_is_the_validated_input_with_transport_fields_reset() -> None:
    plain = _In(org="o", namespace="n")
    stamped = _In(org="o", namespace="n", run_id="session-run")
    assert idem.request_hash(plain) != idem.request_hash(stamped)
    assert idem.request_hash(stamped, unset=("run_id",)) == idem.request_hash(plain)
    # a name the model does not have is ignored, not added
    assert idem.request_hash(plain, unset=("nope",)) == idem.request_hash(plain)
    # defaults count: an explicit default hashes as the omitted field
    assert idem.request_hash(_In(org="o", namespace="n", tags=[])) == idem.request_hash(plain)


def test_the_request_hash_of_a_raw_body_is_its_body_hash() -> None:
    assert idem.request_hash({"a": 1}) == idem.hash_body({"a": 1})
    assert idem.request_hash(["x"], unset=("a",)) == idem.hash_body(["x"])


class _WithCredential(BaseModel):
    org: str
    password: str = Field(json_schema_extra=CREDENTIAL)


def test_a_body_with_a_credential_is_hashed_under_the_deployments_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stored hash of a body that carries a password gives a reader of the table
    nothing to test a guessed one against: without the deployment's key it is not the
    plain hash, and it still tells two credentials apart."""
    from server.settings import settings

    body = _WithCredential(org="o", password="hunter2")
    keyed = idem.request_hash(body)
    assert keyed != idem.hash_body(body.model_dump(mode="json"))
    assert keyed == idem.request_hash(_WithCredential(org="o", password="hunter2"))
    assert keyed != idem.request_hash(_WithCredential(org="o", password="hunter3"))
    monkeypatch.setattr(settings, "jwt_secret", "another-deployment-secret-" + "0" * 32)
    assert idem.request_hash(body) != keyed


def test_every_input_that_carries_a_credential_is_hashed_under_the_key() -> None:
    """A credential the op's input holds at any depth: a nested one would need the
    check to walk the model."""
    from server.operations.registry import ALL_OPERATIONS
    from tests.unit._credential_fields import input_fields, marked

    for op in ALL_OPERATIONS:
        held = [path for path, info in input_fields(op.input_model) if marked(info)]
        assert idem._carries_credential(op.input_model) == bool(held), (op.name, held)
