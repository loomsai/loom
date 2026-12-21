"""Review records of decisions written and projected (`server.memory.app.decision_review`):
memory.verify and stewardship.review of a decision record what they do under the
decision's review lease and write the attestation the records project; an attestation
no record explains is stored as an upgrade record unless an erasure forbids it; a
projection that moved is read again, and one still behind is left to the review leg."""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.core.errors import OverloadedError, PreconditionFailedError, ValidationError
from server.erasure.domain.scopes import ERASED
from server.memory.api.models_crud import MemoryVerifyInput
from server.memory.app import decision_review as dr
from server.memory.app import verify as mv
from server.memory.domain.lineage import EXTRACTOR_AGENT
from server.memory.domain.review_state import ReviewRecord, upgrade_review_id
from server.memory.store import MemoryRow
from server.memory.store import decision_reviews as store
from server.memory.store.pg_memory import HeadMoved
from server.observability import degradations
from tests.unit.test_memory_verify import _sha, _token, _wire

MID = "22222222-2222-4222-8222-222222222222"
VALUE = "Decided Drop the Redis session cache."
SHA = _sha(VALUE)
T0 = datetime(2026, 11, 3, 12, 0, 0, tzinfo=UTC)


def _decision(**over: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": MID,
        "org": "o",
        "namespace": "ns",
        "agent": EXTRACTOR_AGENT,
        "user_id": "-",
        "session_id": "-",
        "memory_key": "decision:redis",
        "memory_type": "decision",
        "value": VALUE,
        "confidence": 0.5,
        "version": 100,
        "pinned": False,
        "created_at": T0 - timedelta(days=2),
        "expires_at": None,
        "actor": "process:cli:decisions",
        "content_sha256": SHA,
        "source_resource_id": "knowledge:ns/zoom://m#Weekly",
    }
    base.update(over)
    return MemoryRow(**base)


class _World:
    """The review records, the lease, the fleet and the audit log, in memory."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.records: list[ReviewRecord] = []
        # The heads stewardship.review and the leg read under the lease.
        self.heads: dict[str, MemoryRow] = {}
        self.over_cap: set[str] = set()
        self.reads: list[list[tuple[str, str]]] = []
        self.deleted: list[list[str]] = []
        self.leases: list[str] = []
        self.busy = False
        self.fleet = True
        self.audits: list[tuple[str, dict[str, Any]]] = []
        self.erasure: str | None = None
        world = self

        async def records_of(org: str, pairs: Any, **kw: Any) -> store.RecordsRead:
            world.reads.append(sorted(pairs))
            ids = {store._uuid_text(m) for _ns, m in pairs}
            by_id: dict[str, list[ReviewRecord]] = {}
            for r in world.records:
                if r.memory_id in ids and r.memory_id not in world.over_cap:
                    by_id.setdefault(r.memory_id, []).append(r)
            return store.RecordsRead(by_id, frozenset(world.over_cap & ids))

        async def insert_records(rows: Any, **kw: Any) -> None:
            world.records.extend(store.record_of(r) for r in rows)

        async def delete_by_review_ids(org: str, ns: str, mid: str, ids: Any, **kw: Any) -> None:
            world.deleted.append(list(ids))
            world.records = [r for r in world.records if r.review_id not in set(ids)]

        class _Lease:
            def __init__(self, name: str) -> None:
                self.name = name

            @contextlib.asynccontextmanager
            async def renewed(self) -> AsyncIterator[Any]:
                world.leases.append(f"take {self.name}")
                try:
                    yield self
                finally:
                    world.leases.append(f"release {self.name}")

        async def take(name: str, **kw: Any) -> Any:
            if world.busy:
                raise dr.leases.LeaseBusy(name)
            return _Lease(name)

        async def fleet_at(ch: Any, migration: int) -> bool:
            return world.fleet

        async def emit(name: str, **kw: Any) -> None:
            world.audits.append((name, kw))

        async def reaching(org: str, ns: str, actor: str, **kw: Any) -> Any:
            return world.erasure

        async def heads_by_ids(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, MemoryRow]:
            assert kw.get("strong")  # the head the review writes over
            return {i: world.heads[i] for i in ids if i in world.heads}

        monkeypatch.setattr(dr.store, "records_of", records_of)
        monkeypatch.setattr(dr.store, "insert_records", insert_records)
        monkeypatch.setattr(dr, "heads_by_ids", heads_by_ids)
        monkeypatch.setattr(dr.store, "delete_by_review_ids", delete_by_review_ids)
        monkeypatch.setattr(dr.leases, "take", take)
        monkeypatch.setattr(dr.machines, "fleet_at", fleet_at)
        monkeypatch.setattr(dr.audit, "emit", emit)
        monkeypatch.setattr(dr, "_erasure_reaching", reaching)
        monkeypatch.setattr(dr, "_ready_until", 0.0)

    def add(
        self, action: str, actor: str, sec: float, *, sha: str = SHA, **over: Any
    ) -> ReviewRecord:
        r = ReviewRecord(
            review_id=over.pop("review_id", f"seed-{len(self.records)}"),
            memory_id=MID,
            action=action,
            via=over.pop("via", "decision.review"),
            actor=actor,
            at=T0 + timedelta(seconds=sec),
            participant=False,
            sha256_before=sha,
            sha256_after=sha,
            fields=(),
            **over,
        )
        self.records.append(r)
        return r

    def actions(self) -> list[tuple[str, str, str]]:
        return [(r.action, r.actor, r.via) for r in self.records]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    set_current_auth(None)
    yield _World(monkeypatch)
    set_current_auth(None)


async def _verify(**kw: Any) -> Any:
    return await mv.handle_memory_verify(MemoryVerifyInput(org="o", memory_id=MID, **kw))


def _written(ch: Any) -> dict[str, Any]:
    """The one version written to loom.memory (the embeddings mirror may follow it)."""
    ((row,),) = [rows for table, rows in ch.inserted if table == "loom.memory"]
    return row


# memory.verify of a decision


async def test_a_persons_verify_records_a_confirm_and_projects_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("Alice@X.com"))
    out = await _verify()
    (confirm,) = world.records
    assert (confirm.action, confirm.actor, confirm.via) == (
        "confirm",
        "human:alice@x.com",
        "memory.verify",
    )
    row = _written(ch)
    assert row["verified_by"] == "human:alice@x.com" and row["verified_sha256"] == SHA
    assert row["verified_at"] == confirm.at.replace(microsecond=0, tzinfo=None)
    assert (out.changed, out.verification, out.verified_by) == (True, "human", "human:alice@x.com")
    assert world.leases == [f"take decision_review:o:{MID}", f"release decision_review:o:{MID}"]


async def test_a_second_person_keeps_the_first_and_moves_the_time(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = world.add("confirm", "human:alice", 1)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=first.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    await _verify()
    assert world.actions()[-1] == ("confirm", "human:bob", "memory.verify")
    row = _written(ch)
    assert row["verified_by"] == "human:alice"
    assert row["verified_at"] == world.records[-1].at.replace(microsecond=0, tzinfo=None)


async def test_a_repeat_writes_no_record_and_moves_the_time_past_every_record(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    mine = world.add("confirm", "human:alice", 1)
    later = world.add("confirm", "human:bob", 30)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=mine.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("ALICE"))
    await _verify()
    assert len(world.records) == 2
    row = _written(ch)
    assert row["verified_by"] == "human:alice"
    # Whole seconds, and newer than every record even within the newest record's second.
    assert row["verified_at"] > later.at.replace(tzinfo=None)
    assert row["verified_at"].microsecond == 0


async def test_a_head_another_review_moved_during_the_wait_is_read_again(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two people confirm at once: the second waits for the lease while the first writes
    a version, and then writes its record and the attestation over that version, which
    the exact write would refuse over the head it read before the wait."""
    from server.memory import store as memory_repo

    alice = world.add("confirm", "human:alice", 1)
    stale = _decision()
    moved = _decision(
        version=101, verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at
    )
    ch = _wire(monkeypatch, moved)  # the store's head: the version alice's review wrote
    reads = [stale]

    async def by_id(memory_id: str, **kw: Any) -> MemoryRow:
        assert kw.get("strong")
        return reads.pop(0) if reads else moved

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    set_current_auth(_token("bob"))
    out = await _verify(if_match_sha256=SHA)
    assert world.actions()[-1] == ("confirm", "human:bob", "memory.verify")
    row = _written(ch)
    assert row["version"] > 101 and row["verified_by"] == "human:alice"
    assert (out.changed, out.verified_by) == (True, "human:alice")


async def test_content_edited_during_the_wait_is_refused_before_a_record(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory import store as memory_repo

    edited = _decision(
        version=101, value="Decided Keep the Redis session cache.", content_sha256=""
    )
    ch = _wire(monkeypatch, edited)
    reads = [_decision()]

    async def by_id(memory_id: str, **kw: Any) -> MemoryRow:
        return reads.pop(0) if reads else edited

    monkeypatch.setattr(memory_repo, "get_by_id", by_id)
    set_current_auth(_token("bob"))
    with pytest.raises(PreconditionFailedError):
        await _verify(if_match_sha256=SHA)
    assert (world.records, ch.inserted) == ([], [])


async def test_a_process_check_never_displaces_a_person(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("ci-bot", sa=True))
    await _verify()
    assert world.actions()[-1] == ("process_checked", "process:ci-bot", "memory.verify")
    assert _written(ch)["verified_by"] == "human:alice"


async def test_a_revoke_clears_what_stands(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    alice = world.add("confirm", "human:alice", 1)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    out = await _verify(revoke=True)
    assert world.actions()[-1] == ("cleared", "human:bob", "memory.verify")
    row = _written(ch)
    assert (row["verified_by"], row["verified_at"], row["verified_sha256"]) == ("", None, "")
    assert (out.changed, out.verification) == (True, "none")


async def test_a_revoke_with_nothing_to_revoke_writes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("bob"))
    out = await _verify(revoke=True)
    assert (out.found, out.changed, ch.inserted, world.records) == (True, False, [], [])


async def test_a_revoke_reads_the_records_when_the_columns_are_behind(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A confirm stands while `verified_by` is '' (its projection failed): the revoke
    still clears it."""
    world.add("confirm", "human:alice", 1)
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("alice"))
    out = await _verify(revoke=True)
    assert world.actions()[-1][0] == "cleared"
    assert out.changed and _written(ch)["verified_by"] == ""


async def test_a_revoke_with_nothing_standing_catches_up_columns_behind(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1)
    world.add("cleared", "human:bob", 2)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    out = await _verify(revoke=True)
    assert len(world.records) == 2
    assert out.changed and _written(ch)["verified_by"] == ""


async def test_a_decision_past_the_record_limit_takes_no_review(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.over_cap.add(MID)
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("alice"))
    with pytest.raises(ValidationError) as e:
        await _verify()
    assert e.value.to_detail()["reason"] == "review_history_full"
    assert ch.inserted == [] and world.records == []


async def test_an_attestation_no_record_explains_is_stored_before_the_new_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = T0.replace(tzinfo=None)
    attested = _decision(verified_by="human:carol", verified_sha256=SHA, verified_at=at)
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    await _verify()
    assert world.actions() == [
        ("confirm", "human:carol", "upgrade"),
        ("confirm", "human:bob", "memory.verify"),
    ]
    assert world.records[0].review_id == upgrade_review_id(MID, SHA, "human:carol", T0)
    assert _written(ch)["verified_by"] == "human:carol"


async def test_an_erased_attester_is_stored_by_the_sentinel(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.erasure = "user"
    attested = _decision(verified_by="human:carol", verified_sha256=SHA, verified_at=T0)
    _wire(monkeypatch, attested)
    set_current_auth(_token("bob"))
    await _verify()
    assert [r.actor for r in world.records] == [ERASED, "human:bob"]


async def test_a_busy_review_answers_overloaded(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.busy = True
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("alice"))
    with pytest.raises(OverloadedError):
        await _verify()
    assert ch.inserted == [] and world.records == []


async def test_other_rows_and_a_fleet_behind_keep_the_plain_path(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wire(monkeypatch, _decision(memory_type="semantic"))
    set_current_auth(_token("alice"))
    await _verify()
    world.fleet = False
    ch = _wire(monkeypatch, _decision())
    await _verify()
    assert (world.leases, world.reads, world.records) == ([], [], [])
    assert _written(ch)["verified_by"] == "human:alice"


# stewardship.review of a decision


async def test_a_stewards_confirmation_is_recorded_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.heads[MID] = _decision()
    assert not await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    assert world.actions() == [("confirm", "human:steward", "stewardship.review")]
    assert await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    assert len(world.records) == 1
    # The verify that follows under `via` records nothing of its own.
    _wire(monkeypatch, _decision())
    set_current_auth(_token("steward"))
    with dr.via(repeat=True):
        await _verify()
    assert len(world.records) == 1
    assert (
        world.leases
        == [
            f"take decision_review:o:{MID}",
            f"release decision_review:o:{MID}",
        ]
        * 3
    )


async def test_a_correction_request_clears_what_stands_and_asks_for_nothing_more(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1)
    attested = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    world.heads[MID] = attested
    await dr.on_stewardship(attested, result="correction_requested", actor="human:steward")
    assert world.actions()[-1] == ("cleared", "human:steward", "stewardship.review")
    world.heads[MID] = _decision()
    await dr.on_stewardship(_decision(), result="correction_requested", actor="human:steward")
    assert len(world.records) == 2


async def test_a_request_for_evidence_is_recorded_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    heads = {MID: _decision()}
    monkeypatch.setattr(dr, "heads_by_ids", _heads(heads))
    writes = _writes(monkeypatch)
    await dr.on_stewardship(_decision(), result="needs_evidence", actor="human:steward")
    await dr.on_stewardship(_decision(), result="needs_evidence", actor="human:steward")
    assert world.actions() == [("needs_evidence", "human:steward", "stewardship.review")]
    assert writes == []  # the columns attest nothing and nothing stands


async def test_a_check_cleared_where_no_verify_follows_is_projected_in_the_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("process_checked", "process:ci-bot", 1)
    monkeypatch.setattr(dr, "heads_by_ids", _heads({MID: _decision()}))
    writes = _writes(monkeypatch)
    await dr.on_stewardship(_decision(), result="correction_requested", actor="human:steward")
    assert world.actions()[-1][0] == "cleared"
    assert writes == []
    assert world.leases == [f"take decision_review:o:{MID}", f"release decision_review:o:{MID}"]


async def test_a_projection_still_behind_leaves_the_record_and_says_so(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("down")

    world.heads[MID] = _decision()
    monkeypatch.setattr(dr, "_reread", broken)
    with degradations.scoped():
        await dr.on_stewardship(_decision(), result="needs_evidence", actor="human:steward")
        notes = degradations.current()
    assert world.actions()[-1][0] == "needs_evidence"
    assert any("followup_behind" in n for n in notes)


async def test_a_stewards_new_confirm_is_projected_at_its_own_time(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The verify after a steward's first confirm takes the projection's own second; only
    a steward's repeat moves `verified_at` past every record."""
    monkeypatch.setattr(dr, "_now", lambda: T0 + timedelta(milliseconds=400))
    world.heads[MID] = _decision()
    repeat = await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    (confirm,) = world.records
    ch = _wire(monkeypatch, _decision())
    set_current_auth(_token("steward"))
    with dr.via(repeat=repeat):
        await _verify()
    assert _written(ch)["verified_at"] == confirm.at.replace(microsecond=0, tzinfo=None)
    attested = _decision(
        version=101, verified_by="human:steward", verified_sha256=SHA, verified_at=confirm.at
    )
    world.heads[MID] = attested
    repeat = await dr.on_stewardship(attested, result="confirmed", actor="human:steward")
    ch = _wire(monkeypatch, attested)
    with dr.via(repeat=repeat):
        await _verify()
    assert repeat and len(world.records) == 1
    assert _written(ch)["verified_at"] == T0.replace(tzinfo=None) + timedelta(seconds=1)


async def test_a_request_for_evidence_in_a_repeats_second_clears_its_attestation(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A steward's repeat dates `verified_at` to the next whole second. A request for
    evidence before that second is recorded after the attestation, so the revoke that
    follows clears it and folds no upgrade confirm."""
    world.add("confirm", "human:steward", 0.4, via="stewardship.review")
    attested = _decision(
        verified_by="human:steward", verified_sha256=SHA, verified_at=T0 + timedelta(seconds=1)
    )
    world.heads[MID] = attested
    monkeypatch.setattr(dr, "_now", lambda: T0 + timedelta(milliseconds=700))
    repeat = await dr.on_stewardship(attested, result="needs_evidence", actor="human:steward")
    ch = _wire(monkeypatch, attested)
    set_current_auth(_token("steward"))
    with dr.via(repeat=repeat):
        await _verify(revoke=True)
    assert [r.action for r in world.records] == ["confirm", "cleared", "needs_evidence"]
    assert _written(ch)["verified_by"] == ""


async def test_a_steward_folds_the_head_read_under_the_lease(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The caller read alice's repeat; a revoke cleared it before the steward took the
    lease. The head read under the lease attests nothing, so no record of alice is
    adopted from the attestation the caller read."""
    alice = world.add("confirm", "human:alice", 0.2)
    world.add("cleared", "human:bob", 0.6)
    read = _decision(
        verified_by="human:alice", verified_sha256=SHA, verified_at=T0 + timedelta(seconds=1)
    )
    world.heads[MID] = _decision(version=101)
    await dr.on_stewardship(read, result="needs_evidence", actor="human:steward")
    assert [r.via for r in world.records].count("upgrade") == 0
    assert world.actions()[-1] == ("needs_evidence", "human:steward", "stewardship.review")
    assert alice in world.records


async def test_a_steward_whose_decision_changed_meanwhile_is_refused_before_a_record(
    world: _World,
) -> None:
    world.heads[MID] = _decision(version=101, value="Decided Keep it.", content_sha256="")
    with pytest.raises(PreconditionFailedError):
        await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    world.heads.clear()
    with pytest.raises(PreconditionFailedError):
        await dr.on_stewardship(_decision(), result="confirmed", actor="human:steward")
    assert world.records == []


_LEASE = f"decision_review:o:{MID}"


@pytest.mark.parametrize(
    ("raised", "message", "retry"),
    [
        (dr.leases.LeaseBusy(_LEASE), dr._BUSY, 1),
        (dr.leases.LeaseUnavailable("x"), dr._BUSY, 2),
        (dr.leases.LeaseLost(_LEASE), dr._LAPSED, 2),
    ],
)
async def test_the_review_lease_answers_overloaded(
    world: _World, monkeypatch: pytest.MonkeyPatch, raised: Exception, message: str, retry: int
) -> None:
    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, **kw: Any) -> AsyncIterator[None]:
        assert name == _LEASE and kw["ttl_s"] == dr.REVIEW_LEASE_TTL_S
        if not isinstance(raised, dr.leases.LeaseLost):
            raise raised
        yield
        raise raised

    monkeypatch.setattr(dr.leases, "cluster_lease", cluster_lease)
    with pytest.raises(OverloadedError) as e:
        async with dr.review_lease("o", MID):
            pass
    detail = e.value.to_detail()
    assert message in str(e.value) and detail.get("retry_after_s") == retry


@pytest.mark.parametrize(
    "raised",
    [
        dr.leases.LeaseUnavailable("x"),
        dr.leases.PostgresLeaseUnavailable("x"),
        dr.leases.LeaseBusy("memory_write:o:ns"),
        dr.leases.LeaseLost("memory_write:o:ns"),
    ],
)
async def test_a_lease_failure_of_the_reviews_own_writes_goes_up_as_it_is(
    world: _World, monkeypatch: pytest.MonkeyPatch, raised: Exception
) -> None:
    """The attestation's write meets a lease store outage: that is no review contention,
    and the Postgres outage keeps its code."""

    @contextlib.asynccontextmanager
    async def cluster_lease(name: str, **kw: Any) -> AsyncIterator[None]:
        yield

    monkeypatch.setattr(dr.leases, "cluster_lease", cluster_lease)
    with pytest.raises(type(raised)) as e:
        async with dr.review_lease("o", MID):
            raise raised
    assert e.value is raised


# sync_projection


def _heads(heads: dict[str, MemoryRow]) -> Any:
    async def read(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, MemoryRow]:
        return {i: heads[i] for i in ids if i in heads}

    return read


def _writes(monkeypatch: pytest.MonkeyPatch, *fail: Exception) -> list[dict[str, Any]]:
    writes: list[dict[str, Any]] = []
    failures = list(fail)

    async def write(row: MemoryRow, *, actor: str, verified_at: Any, sha: str) -> int:
        writes.append({"actor": actor, "verified_at": verified_at, "sha": sha})
        if failures:
            raise failures.pop(0)
        return int(row.version) + 1

    monkeypatch.setattr(mv, "write_attestation", write)
    return writes


async def test_an_agreeing_attestation_is_left(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1)
    row = _decision(verified_by="human:alice", verified_sha256=SHA, verified_at=alice.at)
    writes = _writes(monkeypatch)
    assert await dr.sync_projection(row, world.records, cause="t", caller="human:x") is None
    assert writes == [] and world.audits == []


async def test_a_disagreeing_attestation_is_rewritten_and_audited(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    alice = world.add("confirm", "human:alice", 1.5)
    writes = _writes(monkeypatch)
    assert await dr.sync_projection(_decision(), world.records, cause="t", caller="human:x") == 101
    assert writes == [
        {
            "actor": "human:alice",
            "verified_at": alice.at.replace(microsecond=0, tzinfo=None),
            "sha": SHA,
        }
    ]
    ((name, kw),) = world.audits
    assert (
        name == "decision.review.projection" and kw["subject"]["projected_actor"] == "human:alice"
    )


async def test_a_moved_head_is_read_again_three_times_at_most(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("confirm", "human:alice", 1)
    monkeypatch.setattr(dr, "heads_by_ids", _heads({MID: _decision()}))
    writes = _writes(monkeypatch, *(HeadMoved("moved") for _ in range(3)))
    with pytest.raises(dr.ProjectionBehind):
        await dr.sync_projection(_decision(), world.records, cause="t", caller="human:x")
    assert len(writes) == 3


async def test_an_unstored_upgrade_record_is_stored_before_the_rewrite(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.add("confirm", "human:alice", 0.2)
    # A build without review records attested later, after every record.
    row = _decision(
        verified_by="human:bob", verified_sha256=SHA, verified_at=T0 + timedelta(seconds=5)
    )
    writes = _writes(monkeypatch)
    await dr.sync_projection(row, list(world.records), cause="t", caller="human:x")
    assert world.actions()[-1] == ("confirm", "human:bob", "upgrade")
    assert writes[0]["actor"] == "human:alice"
    # An erasure that forbids storing it stops the rewrite.
    world.records = world.records[:1]
    world.erasure = "namespace"
    writes.clear()
    with pytest.raises(dr.ProjectionBehind):
        await dr.sync_projection(row, list(world.records), cause="t", caller="human:x")
    assert writes == []


# persist_adopted and the erasure ledger


class _Ledger:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.users: list[dict[str, Any]] = []
        self.namespaces: list[dict[str, Any]] = []
        self.later_users: list[dict[str, Any]] = []
        self.fail = False

    async def unfinished(self, org: str, ns: str, scope: Any, since: int, margin: int) -> Any:
        self.calls.append((ns, since))
        if self.fail:
            raise RuntimeError("ledger down")
        second_round = len(self.calls) > 2
        users = self.later_users if second_round else self.users
        return [*users, *self.namespaces]


@pytest.fixture
def ledger(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Ledger:
    led = _Ledger()
    monkeypatch.setattr(dr, "_erasure_reaching", _REAL_REACHING)
    monkeypatch.setattr(dr.ledger_reads, "unfinished_reaching", led.unfinished)

    async def spellings(org: str, subject: str) -> list[str]:
        return [subject, subject.upper()]

    monkeypatch.setattr(dr.aliases, "spellings", spellings)
    return led


_REAL_REACHING = dr._erasure_reaching


def _upgrade(actor: str = "human:carol") -> ReviewRecord:
    return ReviewRecord(
        review_id=upgrade_review_id(MID, SHA, actor, T0),
        memory_id=MID,
        action="confirm",
        via="upgrade",
        actor=actor,
        at=T0,
        participant=False,
        sha256_before=SHA,
        sha256_after=SHA,
        fields=(),
    )


async def test_an_upgrade_record_is_stored_as_is_without_an_erasure(
    world: _World, ledger: _Ledger
) -> None:
    stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert stored == _upgrade() and world.records == [_upgrade()]
    # The user part of the first read reaches back to the ledger's start; the namespace
    # part to the call's start.
    assert ledger.calls[0][1] == 0 and ledger.calls[1][1] > 0


async def test_an_erased_attesters_record_is_stored_by_the_sentinel(
    world: _World, ledger: _Ledger
) -> None:
    ledger.users = [{"scope_type": "user_id", "scope_value": "CAROL"}]
    stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert stored is not None and stored.actor == ERASED
    assert stored.review_id == _upgrade().review_id


async def test_an_erasure_that_began_meanwhile_replaces_the_stored_record(
    world: _World, ledger: _Ledger
) -> None:
    ledger.later_users = [{"scope_type": "user_id", "scope_value": "carol"}]
    stored = await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert world.deleted == [[_upgrade().review_id]]
    assert stored is not None and [r.actor for r in world.records] == [ERASED]


@pytest.mark.parametrize("cause", ["namespace", "unreadable"])
async def test_a_running_namespace_erasure_or_an_unread_ledger_stores_nothing(
    world: _World, ledger: _Ledger, cause: str
) -> None:
    if cause == "namespace":
        ledger.namespaces = [{"scope_type": "namespace", "scope_value": "ns"}]
    else:
        ledger.fail = True
    assert await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="skip") is None
    with pytest.raises(OverloadedError) as e:
        await dr.persist_adopted("o", "ns", _decision(), _upgrade(), on_unread="refuse")
    assert e.value.to_detail().get("retry_after_s", 2) == 2
    assert world.records == []


async def test_a_process_attestation_is_stored_as_is_during_a_persons_erasure(
    world: _World, ledger: _Ledger
) -> None:
    ledger.users = [{"scope_type": "user_id", "scope_value": "ci-bot"}]
    check = _upgrade("process:ci-bot")
    stored = await dr.persist_adopted("o", "ns", _decision(), check, on_unread="refuse")
    assert stored is not None and stored.actor == "process:ci-bot"


def test_the_gate_names_the_migration_that_creates_the_table() -> None:
    from pathlib import Path

    from server.memory.domain.review_state import DECISION_REVIEW_MIGRATION

    (sql,) = Path("schemas/migrations").glob(f"{DECISION_REVIEW_MIGRATION}_*.sql")
    text = sql.read_text()
    assert "CREATE TABLE IF NOT EXISTS loom.decision_reviews" in text
    assert "`fields` Array(LowCardinality(String))" in text
    assert "INDEX idx_at_minmax at TYPE minmax GRANULARITY 1" in text


def test_a_record_holds_names_only() -> None:
    ident = {"namespace": "ns", "agent": "a", "memory_key": "k"}
    kw: dict[str, Any] = dict(
        at=T0,
        review_id="r",
        via="decision.review",
        actor="human:A@X",
        sha_before=SHA,
        sha_after=SHA,
    )
    with pytest.raises(ValueError):
        store.record_row("o", ident, MID, action="correct", fields=("a whole sentence",), **kw)
    with pytest.raises(ValueError):
        store.record_row("o", ident, MID, action="correct", fields=("as_admin",), **kw)
    with pytest.raises(ValueError):
        store.record_row("o", ident, MID, action="confirm", fields=("outcome",), **kw)
    row = store.record_row("o", ident, MID, action="correct", fields=("outcome",), **kw)
    assert row["actor"] == "human:a@x" and store.record_of(row).fields == ("outcome",)
    erased = store.record_row("o", ident, MID, action="confirm", **{**kw, "actor": ERASED})
    assert erased["actor"] == ERASED


async def test_a_ready_fleet_is_cached_and_a_fleet_behind_never(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[int] = []

    async def fleet_at(ch: Any, migration: int) -> bool:
        asked.append(migration)
        return world.fleet

    monkeypatch.setattr(dr.machines, "fleet_at", fleet_at)
    world.fleet = False
    assert not await dr.review_fleet_ready() and not await dr.review_fleet_ready()
    world.fleet = True
    assert await dr.review_fleet_ready() and await dr.review_fleet_ready()
    assert len(asked) == 3
