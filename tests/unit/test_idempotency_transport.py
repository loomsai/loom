"""One idempotency decision for both transports (`gates.idempotency_check`):
the key is scoped to the verified caller, the end user its token is pinned to
included, or for an anonymous call to the authorized org; the validated input is
hashed; a read-only op, one that keeps no replay (`replays`) or a call without a
key never reads the cache, and a keyed write of any other op does."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from pydantic import BaseModel

import server.core.idempotency as idempotency
from server.auth.jwt import AuthInfo
from server.core.errors import BackendUnavailableError
from server.operations.base import Operation, Role
from server.transport import gates


class _In(BaseModel):
    text: str = ""
    run_id: str = ""


class _Out(BaseModel):
    ok: bool = True


async def _handler(inp: Any) -> _Out:
    return _Out()


def _op(
    idempotent: bool = True,
    replays: bool = True,
    role: Role = Role.WRITER,
    name: str = "memory.test_idem_probe",
) -> Operation:
    return Operation(
        name=name,
        input_model=_In,
        output_model=_Out,
        handler=_handler,
        idempotent=idempotent,
        required_role=role,
        replays=replays,
    )


TARGET = gates.Target(org="acme", namespace="n", named_namespace="n", register_namespace="n")


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    seen: list[tuple[str, str]] = []

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        seen.append((key, body_hash))
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(idempotency, "check", _check)
    return seen


def _decide(op: Operation, auth: AuthInfo | None, key: str, inp: _In, **kw: Any) -> gates.Replay:
    return asyncio.run(gates.idempotency_check(op, auth, TARGET, key, inp, transport="http", **kw))


def test_no_key_a_read_or_a_no_replay_op_reads_nothing(reads: list[Any]) -> None:
    read = _op(role=Role.VIEWER)
    assert read.read_only
    assert _decide(_op(), None, "", _In()) == gates.Replay()
    assert _decide(read, None, "k", _In()) == gates.Replay()
    assert _decide(_op(replays=False), None, "k", _In()) == gates.Replay()
    assert _decide(_op(idempotent=False, replays=False), None, "k", _In()) == gates.Replay()
    assert reads == []


def test_a_keyed_write_that_is_not_idempotent_is_checked(reads: list[Any]) -> None:
    decided = _decide(_op(idempotent=False), None, "k", _In(text="x"))
    assert decided.scope is not None and reads == [(decided.scope.key, decided.body_hash)]


@pytest.mark.parametrize(
    ("name", "bound"),
    [
        ("memory.update", True),
        ("memory.update_by_id", True),
        # It revises rows through the update path, under its own op: no key recorded.
        ("memory.apply_everywhere", False),
        ("x.y", False),
    ],
)
def test_a_miss_binds_the_revision_key_of_a_row_replayed_op_only(
    reads: list[Any], name: str, bound: bool
) -> None:
    async def _go() -> tuple[gates.Replay, tuple[str, str] | None, str]:
        decided = await gates.idempotency_check(
            _op(idempotent=False, name=name), None, TARGET, "k", _In(), transport="http"
        )
        return decided, idempotency.row_key(), idempotency.client_op_id()

    decided, row_key, client_op_id = asyncio.run(_go())
    assert decided.scope is not None and decided.body_hash is not None
    expected = (decided.scope.key, decided.body_hash)
    assert row_key == (expected if bound else None)
    assert client_op_id == (f"{expected[0]}.{expected[1]}" if bound else "")


def test_a_call_after_a_keyed_update_binds_no_revision_key(reads: list[Any]) -> None:
    async def _go() -> str:
        update = _op(idempotent=False, name="memory.update")
        await gates.idempotency_check(update, None, TARGET, "k", _In(), transport="http")
        await gates.idempotency_check(update, None, TARGET, "", _In(), transport="http")
        return idempotency.client_op_id()

    assert asyncio.run(_go()) == ""


def test_a_store_that_cannot_answer_refuses_the_keyed_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.core import request_work

    async def _down(key: str, body_hash: str) -> idempotency.CacheResult:
        raise idempotency.unanswered()

    async def _go() -> str:
        bag = request_work.begin()
        with pytest.raises(BackendUnavailableError) as refused:
            await gates.idempotency_check(
                _op(idempotent=False), None, TARGET, "k", _In(), transport="http"
            )
        assert refused.value.status_code == 503 and refused.value.extra.get("retryable")
        return bag.idempotent_replay

    monkeypatch.setattr(idempotency, "check", _down)
    before = idempotency.outcomes().get(("memory.test_idem_probe", "refused"), 0)
    assert asyncio.run(_go()) == "refused"
    assert idempotency.outcomes()[("memory.test_idem_probe", "refused")] == before + 1


@pytest.mark.parametrize(("committed", "counted"), [(True, "committed"), (False, "replayed")])
def test_a_hit_is_counted_by_what_answered_it(
    monkeypatch: pytest.MonkeyPatch, committed: bool, counted: str
) -> None:
    """A hit rebuilt from what an earlier send committed counts as `committed`, a stored
    answer as `replayed`, whatever headers either carries."""
    from server.core import request_work

    hit = idempotency.CacheHit(
        status_code=200,
        body={"ok": True},
        headers={"X-Loom-Idempotent-Replay": "committed"},
        committed=committed,
    )

    async def _check(key: str, body_hash: str) -> idempotency.CacheResult:
        return idempotency.CacheResult(hit=hit, conflict=False)

    async def _admitted(*_a: Any, **_k: Any) -> bool:
        return True

    async def _go() -> str:
        bag = request_work.begin()
        decided = await gates.idempotency_check(
            _op(idempotent=False), None, TARGET, "k", _In(), transport="http"
        )
        assert decided.hit is hit
        return bag.idempotent_replay

    monkeypatch.setattr(idempotency, "check", _check)
    monkeypatch.setattr(gates, "_stored_answer_admitted", _admitted)
    before = idempotency.outcomes().get(("memory.test_idem_probe", counted), 0)
    assert asyncio.run(_go()) == counted
    assert idempotency.outcomes()[("memory.test_idem_probe", counted)] == before + 1


@pytest.mark.parametrize("held", [True, False])
def test_a_committed_update_by_id_is_served_on_the_namespace_that_holds_its_row(
    monkeypatch: pytest.MonkeyPatch, held: bool
) -> None:
    """Under Postgres a resend of a keyed memory.update_by_id whose answer was lost is
    answered from the revision it committed once the caller holds the op's role on the
    namespace that holds the row, as its stored answer is. Fails when the committed answer
    records no namespace: the gate would not serve it, and the resend, sent on as a call
    with no key, would write a second revision."""
    from unittest.mock import AsyncMock, Mock

    from server.auth import authz
    from server.core import pg, request_work
    from server.operations.registry import OPERATIONS_BY_NAME

    revision = {
        "namespace": "team",
        "seq": 1,
        "memory_key": "deploy_day",
        "memory_id": "22222222-2222-2222-2222-222222222222",
        "version": 120,
        "content_sha256": "a" * 64,
    }
    conn = Mock(fetch=AsyncMock(return_value=[revision]))
    asked: list[tuple[str, str, Role, bool]] = []

    async def _check_owned(owner: Any, operation: str, body_hash: str) -> idempotency.CacheResult:
        row = {"operation": operation, "revisions": [["acme", "team", 1]]}
        return idempotency.CacheResult(
            hit=await idempotency._committed_hit(conn, row), conflict=False
        )

    async def _row_in_scope(
        org: str, namespace: str, role: Role, *, files_row: bool = False, **_: Any
    ) -> bool:
        asked.append((org, namespace, role, files_row))
        return held

    async def _go() -> gates.Replay:
        request_work.begin()
        op = OPERATIONS_BY_NAME["memory.update_by_id"]
        return await gates.idempotency_check(op, None, TARGET, "k", _In(), transport="http")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(idempotency, "check_owned", _check_owned)
    monkeypatch.setattr(authz, "row_in_scope", _row_in_scope)
    decided = asyncio.run(_go())
    assert asked == [("acme", "team", Role.WRITER, True)]
    if held:
        assert decided.hit is not None and decided.hit.committed
        assert decided.hit.body == {
            "updated": True,
            "new_version": 120,
            "content_sha256": "a" * 64,
            "idempotent_replay": "committed",
        }
    else:  # runs as a call with no key: its handler hides a row the caller does not reach
        assert decided == gates.Replay()


def test_the_key_is_scoped_to_the_caller_and_an_anonymous_call_to_the_target_org(
    reads: list[Any],
) -> None:
    alice = AuthInfo(
        subject="alice",
        org="acme",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=False,
    )
    anon = _decide(_op(), None, "k", _In(text="x"))
    mine = _decide(_op(), alice, "k", _In(text="x"))
    assert anon.scope is not None and mine.scope is not None
    assert anon.scope.key == idempotency.scoped_key(
        "k", org="acme", subject="", operation="memory.test_idem_probe"
    )
    assert anon.scope.key != mine.scope.key
    assert anon.body_hash == mine.body_hash == idempotency.request_hash(_In(text="x"))


def _alice(**claims: str) -> AuthInfo:
    return AuthInfo(
        subject="alice",
        org="acme",
        namespaces=("n",),
        roles=(Role.WRITER,),
        is_service_account=True,
        **claims,
    )


# What org `acme`, subject `alice`, the probe op and the client key `k` alone hash to, and
# what they hash to with the pin `u1` after them: fixed values, not computed here.
_ALICE_KEY = "3670ba31d9a203cde882404f20e025e451e17765c795217fc777a51768aa6f12"
_ALICE_U1_KEY = "3200188decde728c6084c4ccb1b0d97f4d5a627e4d3128996fc1de238b6cf6c7"


def _keys_of_alice(decided: list[str]) -> None:
    """`decided` holds the keys read for `alice` with no pin, pinned to `u1`, pinned to
    `u2`, with a blank pin and with a padded `u1`: the first is the key of a token with no
    pin, the pinned ones are two others, a blank pin is no pin and a padded one its
    stripped value."""
    no_pin, u1, u2, blank, padded = decided
    assert no_pin == _ALICE_KEY
    assert no_pin == idempotency.scoped_key(
        "k", org="acme", subject="alice", operation="memory.test_idem_probe"
    )
    assert len({no_pin, u1, u2}) == 3
    assert u1 == _ALICE_U1_KEY
    assert (blank, padded) == (no_pin, u1)


# The claims of `alice`'s five tokens: no pin, `u1`, `u2`, a blank pin and a padded `u1`.
_PINS: tuple[dict[str, str], ...] = (
    {},
    {"read_user_id": "u1"},
    {"read_user_id": "u2"},
    {"read_user_id": " "},
    {"read_user_id": " u1 "},
)


def test_the_key_holds_the_end_user_a_token_is_pinned_to(reads: list[Any]) -> None:
    """The key the decision reads holds the end user the caller's token is pinned to, as
    the read scope gate resolves it, and a token with no pin reads the key the org, the
    subject, the op and the client key alone hash to. The body's hash is one for all, and
    each decision makes one read. A key that holds no pin fails this at the count of keys."""
    decided = [_decide(_op(), _alice(**pin), "k", _In(text="x")) for pin in _PINS]
    assert all(replay.scope is not None for replay in decided)
    _keys_of_alice([replay.scope.key for replay in decided if replay.scope is not None])
    assert [key for key, _ in reads] == [r.scope.key for r in decided if r.scope is not None]
    assert {body for _, body in reads} == {idempotency.request_hash(_In(text="x"))}
    assert {(r.scope.org, r.scope.subject) for r in decided if r.scope} == {("acme", "alice")}


def test_under_postgres_the_claim_and_the_row_hold_the_pinned_end_user(
    monkeypatch: pytest.MonkeyPatch, reads: list[Any]
) -> None:
    """Under the Postgres authority the decision hands the same key to the one transaction
    that claims it and reads its row, so the row's `key_hash` and the claim hold the pin
    too. A key that holds no pin fails this at the count of keys."""
    from server.core import pg

    owned: list[str] = []

    async def _check_owned(owner: Any, operation: str, body_hash: str) -> idempotency.CacheResult:
        owned.append(owner.key)
        return idempotency.CacheResult(hit=None, conflict=False)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(idempotency, "check_owned", _check_owned)
    for pin in _PINS:
        _decide(_op(), _alice(**pin), "k", _In(text="x"))
    _keys_of_alice(owned)
    assert reads == []


def test_a_field_the_transport_filled_is_not_part_of_the_hash(reads: list[Any]) -> None:
    stamped = _decide(_op(), None, "k", _In(text="x", run_id="r1"), unset=("run_id",))
    asked = _decide(_op(), None, "k", _In(text="x"))
    assert stamped.body_hash == asked.body_hash


def test_the_speaker_preview_never_replays(reads: list[Any]) -> None:
    """Its answer names the person (emails, sample turns, titles): a stored replay would
    keep that in `loom.idempotency`, which no erasure reaches."""
    from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["erasure.speaker_preview"]
    assert op.replays is False
    inp = ErasureSpeakerPreviewInput(
        org="acme", namespaces=["n"], identifiers={"emails": ["ana@acme.com"]}
    )
    replay = asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))
    assert replay == gates.Replay()
    assert reads == []


def test_an_instructions_sync_never_replays(reads: list[Any]) -> None:
    """Fails when `memory.instructions_sync` sent with a key reads the stored answer. Its
    handler admits the caller on each namespace the call lists and notes no single one, so
    a stored answer would record none to check its repeat on: the repeat runs."""
    from server.memory.api.models_instructions import InstructionsSyncInput
    from server.operations.registry import OPERATIONS_BY_NAME

    op = OPERATIONS_BY_NAME["memory.instructions_sync"]
    assert op.replays is False
    inp = InstructionsSyncInput(org="acme", repo="repo:0123456789")
    replay = asyncio.run(gates.idempotency_check(op, None, TARGET, "k", inp, transport="http"))
    assert replay == gates.Replay()
    assert reads == []
