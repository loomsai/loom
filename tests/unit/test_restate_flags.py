"""A replaced value's restatements (`server.memory.app.restates`).

A write that replaces a live value probes the replaced text, after the write, as a new
write's text is judged: each decided, unpinned row of another key within the conflict
threshold that does not restate the new value is flagged `conflicted` against the row
that replaced it, by a mark that runs after the response. The flag is one-sided: the
restater names the successor, and the successor is never written. Nothing is deleted,
and a probe that fails leaves the write as it was.

`mark_restaters` and `write_versions_by_ids` are the real ones over a table of heads, and
the key write locks the real ones over a fake lease table; the peer statements, the
namespace row, the floor, the allowlist and the audit row are faked.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field, replace
from datetime import datetime
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.core.hashing import sha256_value_json
from server.memory import store as memory_repo
from server.memory.app import conflicts as cf
from server.memory.app import conflicts_ops, restates, update
from server.memory.app.bulk_rows import _BulkWriteState
from server.memory.domain import fact_scope
from server.memory.domain.conflicts import ConflictResult, WriteConfig
from server.memory.domain.embed_text import embedding_texts
from server.memory.store import conflicts as conflicts_repo
from server.memory.store import key_write_lock, lifecycle, pg_memory
from server.memory.store.conflict_resolver import key_identity
from server.observability import audit, degradations
from server.settings import settings
from tests.unit.claims_fake import fake_key_locks
from tests.unit.memory_store import heads_from

S = "aaaaaaaa-0000-0000-0000-000000000001"  # the revised row, which holds the new value
R = "aaaaaaaa-0000-0000-0000-000000000002"  # a row that restates the replaced value
X = "aaaaaaaa-0000-0000-0000-000000000003"  # a row R was flagged against before
OLD = "Staging deploys run every Friday at 17:00 from the release branch"
NEW = "Staging deploys now go out on Tuesday mornings, cut from main"
RESTATED = "Every Friday at 17:00 staging deploys run from the release branch"
VECTOR = [0.1, 0.2, 0.3]


def _stored(value: Any) -> str:
    return json.dumps(value)


def _row(
    mid: str, key: str, value: Any, *, status: str = "active", **over: Any
) -> memory_repo.MemoryRow:
    base: dict[str, Any] = {
        "memory_id": mid,
        "org": "acme",
        "namespace": "ops",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": value,
        "value_text": _stored(value),
        "content_sha256": f"sha-{mid[-1]}",
        "confidence": 1.0,
        "version": 3,
        "pinned": False,
        "created_at": datetime(2026, 9, 1),
        "updated_at": datetime(2026, 9, 1),
        "expires_at": None,
        "source_trace": "",
        "status": status,
    }
    return memory_repo.MemoryRow(**{**base, **over})


def _peer(row: memory_repo.MemoryRow, dist: float = 0.05, **over: Any) -> dict[str, Any]:
    """`row` as the peer statements answer it."""
    return {
        "memory_id": row.memory_id,
        "memory_key": row.memory_key,
        "value": row.value_text,
        "pinned": row.pinned,
        "agent": row.agent,
        "user_id": row.user_id,
        "session_id": row.session_id,
        "undecided": False,
        "dist": dist,
        "scope_tags": fact_scope.scope_tag_subset(row.tags),
        **over,
    }


@dataclass
class _Table:
    """The namespace's heads, what was written over them and what the probe read."""

    rows: dict[str, memory_repo.MemoryRow]
    written: list[dict[str, Any]] = field(default_factory=list)
    peers: list[dict[str, Any]] = field(default_factory=list)
    peer_reads: list[dict[str, Any]] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    audit: list[dict[str, Any]] = field(default_factory=list)
    drops: list[tuple[str, str, str, int]] = field(default_factory=list)
    allowed: dict[str, tuple[str, str]] = field(default_factory=dict)
    policy: str = "auto_reinforce"
    # The conflict threshold of each type, and the max distance beside it.
    floors: dict[str, tuple[float, float]] = field(
        default_factory=lambda: {"semantic": (0.8, 0.2), "preference": (0.95, 0.05)}
    )
    events: list[str] = field(default_factory=list)

    def change(self, mid: str, **update: Any) -> None:
        self.rows[mid] = self.rows[mid].model_copy(update=update)


@pytest.fixture
def table(monkeypatch: pytest.MonkeyPatch) -> _Table:
    """S replaced OLD with NEW; R still states OLD in other words."""
    t = _Table(
        {
            S: _row(S, "staging_deploy_day", NEW),
            R: _row(R, "deploy_schedule_note", RESTATED),
            X: _row(X, "release_branch_rule", "Release branches are cut on Thursdays"),
        }
    )
    t.peers = [_peer(t.rows[R])]

    async def get_by_id(mid: str, **_: Any) -> Any:
        row = t.rows.get(mid)
        return row if row is not None and row.tombstoned_at is None else None

    heads = heads_from(get_by_id)

    async def read_heads(*a: Any, **kw: Any) -> dict[str, Any]:
        t.events.append("head>")
        await asyncio.sleep(0)
        t.events.append("head<")
        return await heads(*a, **kw)

    async def insert(built: list[dict[str, Any]], **_: Any) -> None:
        t.written.extend(built)
        for v in built:
            t.change(
                str(v["memory_id"]),
                status=v["status"],
                conflict_with=list(v["conflict_with"]),
                version=int(v["version"]),
            )

    async def mirror(built: list[dict[str, Any]], **_: Any) -> int:
        return len(built)

    async def ns_row(*_: Any, **__: Any) -> dict[str, Any]:
        t.reads.append("namespace")
        return {"default_conflict_policy": t.policy}

    async def floor(
        _org: str, _ns: str, memory_type: str, *, ns_row: Any = None
    ) -> tuple[float, float]:
        # As `resolve_conflict_floor` reads: the type's config, and the namespace row when
        # the caller holds none.
        t.reads.extend(["floor"] if ns_row is not None else ["floor", "namespace"])
        return t.floors[memory_type]

    async def peer_rows(**kw: Any) -> list[dict[str, Any]]:
        t.events.append("peers>")
        t.peer_reads.append(kw)
        await asyncio.sleep(0)
        t.events.append("peers<")
        # As the peer statements answer: rows of the type asked and the write's scope key.
        typed = [
            dict(p) for p in t.peers if t.rows[p["memory_id"]].memory_type == kw["memory_type"]
        ]
        return fact_scope.peers_for(typed, kw["write_scope"])

    async def allowlisted(*_: Any, **__: Any) -> dict[str, tuple[str, str]]:
        t.reads.append("allowlist")
        return t.allowed

    async def emit(event_type: str, **kw: Any) -> str:
        t.audit.append({"event_type": event_type, **kw})
        return "hash"

    def drop(_org: str, _ns: str, stage: str, reason: str, *, item: str, n: int) -> None:
        t.drops.append((stage, reason, item, n))

    monkeypatch.setattr(lifecycle, "heads_by_ids", heads)
    monkeypatch.setattr(memory_repo, "heads_by_ids", read_heads)
    monkeypatch.setattr(lifecycle, "insert_memory_versions", insert)
    monkeypatch.setattr(lifecycle, "mirror_status_to_embeddings", mirror)
    monkeypatch.setattr(lifecycle, "_default_client", lambda: object())
    monkeypatch.setattr(conflicts_repo, "namespace_write_row", ns_row)
    monkeypatch.setattr(cf, "resolve_conflict_floor", floor)
    monkeypatch.setattr(cf, "peer_rows", peer_rows)
    monkeypatch.setattr(conflicts_repo, "allowlisted_peers", allowlisted)
    monkeypatch.setattr(audit, "emit", emit)
    monkeypatch.setattr(restates, "record_drop", drop)
    fake_key_locks(monkeypatch, wait_s=5.0)
    return t


FULL = WriteConfig(threshold=0.8, policy="auto_reinforce", allowlisted={}, memory_type="semantic")


def _probe(table: _Table, cfg: WriteConfig = FULL, **over: Any) -> restates.RestateProbe:
    s = table.rows[S]
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "ops",
        "successor_id": S,
        "successor_key": s.memory_key,
        "retired_type": "semantic",
        "successor_type": "semantic",
        "new_value": s.value_text,
        "successor_sha": s.content_sha256,
        "retired_sha": "sha-old",
        "retired_embedding": VECTOR,
        "user_id": "-",
        "write_scope": fact_scope.EVERYWHERE_KEY,
        "op": "memory.update_by_id",
        "cfg": cfg,
    }
    return restates.RestateProbe(**{**base, **over})


async def _flag(probe: restates.RestateProbe, **kw: Any) -> list[str]:
    """`flag_restaters`, then the mark it leaves for after the response: the ids listed."""
    marking = await restates.flag_restaters(probe, **kw)
    return [] if marking is None else await marking


def _lock(row: memory_repo.MemoryRow) -> Any:
    """`row`'s key write lock, as another writer of it takes it."""
    return key_write_lock.key_write_locks.hold("acme", "ops", *key_identity(row))


# ---- what counts as replaced, and as a restatement


def test_retired_text_is_empty_when_nothing_searchable_is_retired() -> None:
    old = _row(S, "staging_deploy_day", OLD)
    text = embedding_texts("semantic", OLD, _stored(OLD), "staging_deploy_day")[1]
    assert restates.retired_text(old, _stored(NEW)) == text  # what memory.set embedded
    assert restates.retired_text(old, _stored(OLD)) == ""  # the same value replaces nothing
    assert restates.retired_text(old.model_copy(update={"sensitivity": "high"}), "x") == ""
    assert restates.retired_text(old.model_copy(update={"memory_type": "episodic"}), "x") == ""
    assert restates.retired_text(old.model_copy(update={"memory_type": "definition"}), "x") == ""


def test_candidates_keep_close_decided_unpinned_rows_only() -> None:
    near = {"value": _stored(RESTATED), "dist": 0.1}
    rows = [
        {"memory_id": R, **near},
        {"memory_id": "pinned", **near, "pinned": True},
        {"memory_id": "undecided", **near, "undecided": True},
        {"memory_id": "far", "value": _stored(RESTATED), "dist": 0.3},
        {"memory_id": S, **near},  # the successor
        {"memory_id": X, **near},  # a peer the write's own verdict flagged
        {"memory_id": "same", "value": _stored(NEW.upper()), "dist": 0.1},  # restates NEW
    ]
    kept = restates.candidates(
        rows, threshold=0.8, successor_id=S, verdict_peer_ids={X}, new_value=_stored(NEW)
    )
    assert [r["memory_id"] for r in kept] == [R]


def test_an_allow_with_the_new_text_exempts_and_one_with_the_old_text_does_not() -> None:
    rows = [_peer(_row(R, "deploy_schedule_note", RESTATED))]
    peer_sha = sha256_value_json(_stored(RESTATED))

    def kept(pair: tuple[str, str]) -> list[str]:
        allowed = {"deploy_schedule_note": pair}
        return [r["memory_id"] for r in cf.without_exempt(rows, allowed, _stored(NEW))]

    assert kept((sha256_value_json(_stored(NEW)), peer_sha)) == []
    assert kept((sha256_value_json(_stored(OLD)), peer_sha)) == [R]  # allowed against OLD
    assert kept(("", "")) == []  # an allow by key exempts any text


def test_an_object_in_another_key_order_replaces_nothing_and_restates_the_new_value() -> None:
    """`{"b": 2, "a": 1}` written over `{"a": 1, "b": 2}` holds the same content: its write
    embeds no replaced text, and a row of another key holding the object in the first
    order restates the new value, so it is never flagged against it."""
    old = _row(S, "deploy_window", {"a": 1, "b": 2})
    reordered = _stored({"b": 2, "a": 1})
    assert restates.retired_text(old, reordered) == ""
    peer = {"memory_id": R, "value": _stored({"a": 1, "b": 2}), "dist": 0.0}
    kept = restates.candidates(
        [peer], threshold=0.8, successor_id=S, verdict_peer_ids=(), new_value=reordered
    )
    assert kept == []


@pytest.mark.parametrize(
    "successor",
    [
        {"tags": ["source:claude-code", "source_role:assistant"], "memory_type": "preference"},
        {"sensitivity": "high"},
        {"memory_type": "episodic"},
        {"memory_type": "definition"},
        {"status": "duplicate"},
        {"status": "proposed"},
        {"memory_type": "semantic", "source_trace": "observe.extract:event:a>b"},
    ],
    ids=["undecided", "high", "no-vectors", "definition", "duplicate", "proposed", "event"],
)
def test_revision_probe_is_none_for_a_successor_that_disputes_nothing(
    successor: dict[str, Any],
) -> None:
    old = _row(S, "staging_deploy_day", OLD)
    row = memory_repo.build_memory_version_row(old, value=_stored(NEW), **successor)
    kw: dict[str, Any] = {"op": "memory.set", "cfg": FULL}
    assert restates.revision_probe(old, row, VECTOR, **kw) is None
    assert restates.revision_probe(old, row | {"status": "active"}, [], **kw) is None
    plain = memory_repo.build_memory_version_row(old, value=_stored(NEW))
    probe = restates.revision_probe(old, plain, VECTOR, **kw)
    assert probe is not None and (probe.successor_id, probe.retired_sha) == (S, "sha-1")
    assert probe.write_scope == fact_scope.EVERYWHERE_KEY


def test_a_probing_revision_names_no_peer() -> None:
    """A probing write builds its successor with no `conflict_with`, so the successor
    never names a restater back and a resolve of the restater writes it alone."""
    old = _row(S, "staging_deploy_day", OLD, status="conflicted", conflict_with=[R])
    assert memory_repo.build_revision_row(old, {"value": _stored(NEW)})["conflict_with"] == []
    for verdict in ("clear", "refines", "conflict"):
        _, cols = update._status_columns(ConflictResult(verdict=verdict, peers=[]))
        assert cols["conflict_with"] == []


async def test_embed_with_retired_is_one_provider_request() -> None:
    calls: list[list[str]] = []

    class Embedder:
        dim = 2

        async def embed_many(self, texts: list[str]) -> list[list[float]]:
            calls.append(list(texts))
            return [[float(i), 1.0] for i in range(len(texts))]

    vectors, retired = await restates.embed_with_retired(Embedder(), ["value", "key"], "old")
    assert calls == [["value", "key", "old"]]
    assert (vectors, retired) == ([[0.0, 1.0], [1.0, 1.0]], [2.0, 1.0])
    assert await restates.embed_with_retired(Embedder(), ["value"], "") == ([[0.0, 1.0]], [])
    assert calls[-1] == ["value"]


# ---- the mark


async def _mark(table: _Table, *ids: str, sha: str | None = None) -> cf.MarkedRestaters:
    return await cf.mark_restaters(
        org="acme",
        namespace="ops",
        successor_id=S,
        successor_sha=table.rows[S].content_sha256 if sha is None else sha,
        peer_values={mid: table.rows[mid].value_text for mid in ids},
    )


async def test_mark_restaters_is_one_sided_and_guards_the_successor(table: _Table) -> None:
    assert await _mark(table, R, sha="sha-moved") == cf.MarkedRestaters({}, [], True)
    assert table.written == []  # the successor no longer holds the judged value
    marked = await _mark(table, R)
    assert list(marked.flagged) == [R] and not marked.successor_moved
    assert [str(v["memory_id"]) for v in table.written] == [R]
    assert (table.rows[R].status, table.rows[R].conflict_with) == ("conflicted", [S])
    assert (table.rows[S].status, table.rows[S].conflict_with) == ("active", [])


@pytest.mark.parametrize(
    "moved",
    [{"pinned": True}, {"status": "superseded"}, {"value_text": _stored("Revised since")}],
    ids=["pinned", "retired", "revised"],
)
async def test_mark_restaters_leaves_a_restater_that_moved(
    table: _Table, moved: dict[str, Any]
) -> None:
    values = {R: table.rows[R].value_text}
    table.change(R, **moved)
    marked = await cf.mark_restaters(
        org="acme", namespace="ops", successor_id=S, successor_sha="sha-1", peer_values=values
    )
    assert marked == cf.MarkedRestaters({}, [], False) and table.written == []


async def test_a_distilled_event_is_never_flagged_as_a_restater(table: _Table) -> None:
    # It disputes nothing, and the conflict resolver reads a released event no more: a
    # one-sided flag on it would stay on the review queue.
    table.change(R, source_trace="observe.extract:event:obs:1>obs:2")
    assert await _mark(table, R) == cf.MarkedRestaters({}, [], False)
    assert table.written == []


async def test_an_already_flagged_restater_is_listed_not_rewritten(table: _Table) -> None:
    table.change(R, status="conflicted", conflict_with=[S])
    assert await _mark(table, R) == cf.MarkedRestaters({}, [R], False)
    assert table.written == []


async def test_a_settled_active_restater_is_flagged_again(table: _Table) -> None:
    # R and S were settled with `allow` once; R keeps naming S, and is active.
    table.change(R, conflict_with=[S])
    marked = await _mark(table, R)
    assert list(marked.flagged) == [R]
    assert (table.rows[R].status, table.rows[R].conflict_with) == ("conflicted", [S])


async def test_mark_restaters_records_the_prior_state_and_what_it_wrote(
    table: _Table,
) -> None:
    other = "bbbbbbbb-0000-0000-0000-000000000009"
    table.change(X, status="conflicted", conflict_with=[other])
    table.change(X, version=7)
    marked = await _mark(table, R, X)
    assert marked.flagged == {
        R: cf.FlaggedRestater(sha256_value_json(table.rows[R].value_text), False, 4, (S,)),
        X: cf.FlaggedRestater(sha256_value_json(table.rows[X].value_text), True, 8, (other, S)),
    }
    assert {str(v["memory_id"]): v["version"] for v in table.written} == {R: 4, X: 8}
    assert table.rows[X].conflict_with == [other, S]


async def test_the_write_answers_while_its_mark_waits_for_a_restaters_key_lock(
    table: _Table,
) -> None:
    """A writer that holds R's key lock (the conflict resolver unlinking a settled peer)
    writes R before the mark reads it. The probe returns once its reads are done, so the
    write answers without waiting for that lock; the mark, after the response, lands above
    that write and keeps it."""
    table.change(R, status="conflicted", conflict_with=[X])
    async with _lock(table.rows[R]):
        marking = await asyncio.wait_for(restates.flag_restaters(_probe(table)), timeout=1.0)
        assert marking is not None and "peers<" in table.events
        await asyncio.sleep(0.05)
        assert not marking.done() and table.written == []  # waiting for the lock
        table.change(R, status="active", conflict_with=[], version=4)  # the unlink
    assert await marking == [R]
    assert (table.rows[R].status, table.rows[R].conflict_with) == ("conflicted", [S])
    assert table.rows[R].version == 5 and table.drops == []


async def test_a_successor_revised_while_the_mark_waits_leaves_its_restaters_recorded(
    table: _Table, caplog: pytest.LogCaptureFixture
) -> None:
    """S's key is written again while the mark waits for R's key lock: the mark writes
    nothing, and R, which S's next probe never judges, is logged and recorded as a drop."""
    with caplog.at_level(logging.WARNING, logger=restates.__name__):
        async with _lock(table.rows[R]):
            marking = await restates.flag_restaters(_probe(table))
            assert marking is not None
            await asyncio.sleep(0.05)
            assert not marking.done()  # waiting for R's lock
            later = _stored("Staging deploys go out on Wednesdays")
            table.change(S, value_text=later, content_sha256="sha-later")
        assert await marking == []
    assert table.written == [] and table.audit == []
    assert (table.rows[R].status, table.rows[R].conflict_with) == ("active", [])
    assert "1 of 1 restaters left unflagged, the successor no longer holds" in caplog.text
    assert table.drops == [("restates.mark", "successor_moved", "staging_deploy_day", 1)]


async def test_busy_restater_locks_cost_the_mark_one_wait_in_all(
    table: _Table, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """R's and X's key locks are held past the lock's wait: the mark tries the second with
    what the first left of one wait, not a wait of its own, leaves both out, writes and
    records nothing, and logs and records the drop of both."""
    fake_key_locks(monkeypatch, wait_s=0.2)
    table.peers.append(_peer(table.rows[X]))
    locks = key_write_lock.key_write_locks
    waits: list[float | None] = []
    hold = locks.hold

    def counted(*key: str, wait_s: float | None = None) -> Any:
        waits.append(wait_s)
        return hold(*key, wait_s=wait_s)

    async with _lock(table.rows[R]), _lock(table.rows[X]):
        monkeypatch.setattr(locks, "hold", counted)
        marking = await restates.flag_restaters(_probe(table))
        assert marking is not None
        with caplog.at_level(logging.WARNING, logger=restates.__name__):
            assert await marking == []
    assert len(waits) == 2 and 0 < (waits[0] or 0) <= 0.2 and waits[1] == 0.0
    assert table.written == [] and table.audit == []
    assert "2 of 2 restaters left unflagged" in caplog.text
    assert table.drops == [("restates.mark", "lock_busy", "staging_deploy_day", 2)]


async def test_a_restater_whose_lock_is_not_taken_is_left_out_alone(
    table: _Table, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The restater whose lock comes second in lock-name order is held past the wait: the
    first is flagged and recorded, the held one is left as it was."""
    fake_key_locks(monkeypatch, wait_s=0.05)
    table.peers.append(_peer(table.rows[X]))
    free, held = sorted(
        (R, X),
        key=lambda mid: key_write_lock.lock_name("acme", "ops", *key_identity(table.rows[mid])),
    )
    async with _lock(table.rows[held]):
        marking = await restates.flag_restaters(_probe(table))
        assert marking is not None
        with caplog.at_level(logging.WARNING, logger=restates.__name__):
            assert await marking == [free]
    assert (table.rows[free].conflict_with, table.rows[held].conflict_with) == ([S], [])
    assert [i["memory_id"] for i in table.audit[0]["subject"]["flagged"]] == [free]
    assert "1 of 2 restaters left unflagged" in caplog.text
    assert table.drops == [("restates.mark", "lock_busy", "staging_deploy_day", 1)]


async def test_a_mark_that_fails_after_the_response_is_logged_and_recorded_as_a_drop(
    table: _Table, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def down(**_: Any) -> cf.MarkedRestaters:
        raise ConnectionError("ClickHouse is down")

    monkeypatch.setattr(cf, "mark_restaters", down)
    degradations.begin()
    marking = await restates.flag_restaters(_probe(table))
    assert marking is not None
    with caplog.at_level(logging.WARNING, logger=restates.__name__):
        assert await marking == []
    assert "staging_deploy_day: ConnectionError" in caplog.text
    assert degradations.current() == []  # the answer does not wait for the mark
    assert table.written == [] and table.audit == []
    assert table.drops == [("restates.mark", "failed", "staging_deploy_day", 1)]


# ---- the probe


async def test_flag_restaters_flags_a_restater_and_records_it(table: _Table) -> None:
    assert await _flag(_probe(table)) == [R]
    assert (table.rows[R].status, table.rows[R].conflict_with) == ("conflicted", [S])
    # The peers of the replaced text, in the writer's scope, at the threshold.
    (read,) = table.peer_reads
    assert read["embedding"] == VECTOR and read["memory_key"] == "staging_deploy_day"
    assert read["max_distance"] == pytest.approx(0.2) and read["user_id"] == "-"


@pytest.mark.parametrize("cfg", ["full", "empty"])
async def test_flag_restaters_reads_only_what_the_write_config_lacks(
    table: _Table, cfg: str
) -> None:
    probe = _probe(table, FULL if cfg == "full" else WriteConfig())
    assert await _flag(probe) == [R]
    wanted = [] if cfg == "full" else ["namespace", "floor", "allowlist"]
    assert table.reads == wanted


async def test_flag_restaters_reads_the_head_and_the_peers_together(table: _Table) -> None:
    await _flag(_probe(table))
    assert table.events == ["head>", "peers>", "head<", "peers<"]


@pytest.mark.parametrize("cfg", ["prefetched", "batch", "read"])
async def test_flag_restaters_skips_append_only(table: _Table, cfg: str) -> None:
    table.policy = "append_only"
    configs = {
        "prefetched": replace(FULL, policy="append_only"),
        # A batch's: the policy from its namespace row, no threshold read under append_only.
        "batch": WriteConfig(policy="append_only"),
        "read": WriteConfig(),
    }
    assert await _flag(_probe(table, configs[cfg])) == []
    assert table.peer_reads == [] and table.written == []
    # A known policy reads nothing; an unknown one reads the namespace row alone.
    assert table.reads == (["namespace"] if cfg == "read" else [])


@pytest.mark.parametrize(
    "moved",
    [{"value_text": _stored("Deploys are paused")}, {"status": "superseded"}, {"tombstoned": 1}],
    ids=["revised", "retired", "deleted"],
)
async def test_flag_restaters_skips_a_successor_that_moved(
    table: _Table, moved: dict[str, Any]
) -> None:
    if moved.pop("tombstoned", None):
        moved["tombstoned_at"] = datetime(2026, 9, 2)
    probe = _probe(table)
    table.change(S, **moved)
    assert await _flag(probe) == []
    assert table.written == [] and table.audit == []


async def test_flag_restaters_leaves_a_restater_the_postgres_authority_erased(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ClickHouse still holds an erased row until the erasure's ClickHouse steps run: the
    probe leaves it, as a write's own verdict does, and writes and records nothing."""
    asked: list[list[str]] = []

    async def erased(org: str, namespace: str, ids: list[str]) -> set[str]:
        asked.append(ids)
        return {R} & set(ids)

    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(pg_memory, "erased_ids", erased)
    degradations.begin()
    assert await _flag(_probe(table)) == []
    assert asked == [[R]] and degradations.current() == []
    assert table.written == [] and table.audit == []


async def test_flag_restaters_never_raises_and_notes_restates_unflagged(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(**_: Any) -> list[dict[str, Any]]:
        raise ConnectionError("ClickHouse is down")

    monkeypatch.setattr(cf, "peer_rows", down)
    degradations.begin()
    assert await restates.flag_restaters(_probe(table)) is None
    assert "memory.update_by_id: restates_unflagged (ConnectionError)" in degradations.current()
    assert table.written == []


async def test_the_audit_row_names_ids_and_hashes_never_a_value(table: _Table) -> None:
    table.change(R, conflict_with=[X], status="conflicted")
    table.change(X, conflict_with=[S], status="conflicted")  # flagged against S before
    table.peers.append(_peer(table.rows[X]))
    assert await _flag(_probe(table)) == [R, X]
    (row,) = table.audit
    assert row["event_type"] == "memory.restates_flagged" and row["actor"] == "process:loom"
    identity = {"agent": "a", "user_id": "-", "session_id": "-"}
    assert row["subject"] == {
        "memory_id": S,
        "memory_key": "staging_deploy_day",
        "content_sha256": "sha-1",
        "retired_sha256": "sha-old",
        "count": 1,
        "flagged": [
            {
                "memory_id": R,
                "memory_key": "deploy_schedule_note",
                **identity,
                # The hash conflicts.list serves as the row's `content_sha256`.
                "value_sha256": conflicts_ops._sha256(table.rows[R].value_text),
                "was_conflicted": True,
                "version": 4,
                "conflict_with": [X, S],
            }
        ],
        "already": [{"memory_id": X, "memory_key": "release_branch_rule", **identity}],
    }
    assert RESTATED not in json.dumps(row) and NEW not in json.dumps(row)


async def test_a_row_holding_the_new_object_in_another_key_order_is_not_flagged(
    table: _Table,
) -> None:
    table.change(S, value={"b": 2, "a": 1}, value_text=_stored({"b": 2, "a": 1}))
    table.change(R, value={"a": 1, "b": 2}, value_text=_stored({"a": 1, "b": 2}))
    table.peers = [_peer(table.rows[R], dist=0.0)]
    assert await _flag(_probe(table)) == []
    assert table.written == [] and table.audit == []


SESSION = ["scope:session", "lineage:abc"]


@pytest.mark.parametrize(
    ("successor_tags", "restater_tags", "flagged"),
    [(SESSION, [], False), ([], SESSION, False), ([], [], True)],
    ids=["session-successor", "session-restater", "both-everywhere"],
)
async def test_a_restater_in_another_scope_is_not_flagged(
    table: _Table, successor_tags: list[str], restater_tags: list[str], flagged: bool
) -> None:
    """A session override does not put the standing rule out of date, nor the other way
    round: only a restater of the successor's scope key is flagged."""
    table.change(S, tags=successor_tags)
    table.change(R, tags=restater_tags)
    table.peers = [_peer(table.rows[R])]
    successor = memory_repo.build_memory_version_row(table.rows[S], value=table.rows[S].value_text)
    probe = restates.revision_probe(
        _row(S, "staging_deploy_day", OLD), successor, VECTOR, op="memory.set", cfg=FULL
    )
    assert probe is not None and probe.write_scope == fact_scope.scope_key(successor_tags, "-")
    assert await _flag(_probe(table, write_scope=probe.write_scope)) == ([R] if flagged else [])
    assert table.rows[R].status == ("conflicted" if flagged else "active")
    assert bool(table.audit) is flagged and bool(table.written) is flagged


async def test_a_retyped_key_probes_the_rows_of_its_old_and_new_types(table: _Table) -> None:
    """memory.set may change a live key's type. The probe reads the rows of the type the
    key had, which a write of the old value is compared with, and of the new type, each at
    its own type's threshold: the write's config holds the new type's."""
    near, far = "aaaaaaaa-0000-0000-0000-000000000008", "aaaaaaaa-0000-0000-0000-000000000009"
    table.rows[near] = _row(near, "deploy_preference", RESTATED, memory_type="preference")
    table.rows[far] = _row(far, "deploy_habit", RESTATED, memory_type="preference")
    table.change(S, memory_type="preference")
    table.peers = [
        _peer(table.rows[R], dist=0.1),  # within semantic's 0.8
        _peer(table.rows[near], dist=0.03),  # within preference's 0.95
        _peer(table.rows[far], dist=0.1),  # not within preference's 0.95
    ]
    successor = memory_repo.build_memory_version_row(table.rows[S])
    write_cfg = replace(FULL, threshold=0.95, memory_type="preference")
    old = _row(S, "staging_deploy_day", OLD)
    probe = restates.revision_probe(old, successor, VECTOR, op="memory.set", cfg=write_cfg)
    assert probe is not None
    assert sorted(await _flag(probe)) == sorted([R, near])
    for mid in (R, near):
        assert (table.rows[mid].status, table.rows[mid].conflict_with) == ("conflicted", [S])
    assert table.rows[far].status == "active"
    assert [(read["memory_type"], read["max_distance"]) for read in table.peer_reads] == [
        ("semantic", pytest.approx(0.2)),
        ("preference", pytest.approx(0.05)),
    ]
    # Semantic's floor, which reads the namespace row: the write's config holds preference's.
    assert table.reads == ["floor", "namespace"]


async def test_nothing_flagged_writes_no_audit_row(table: _Table) -> None:
    table.peers = [_peer(table.rows[R], dist=0.3)]  # below the threshold
    assert await _flag(_probe(table)) == []
    assert table.audit == [] and table.written == []


# ---- a batch's replaced texts


def _batch(**over: Any) -> _BulkWriteState:
    """A batch over the stored rows `old_*` that revises `a` and `b`, writes the new key
    `c`, a definition `d`, a key whose stored row is superseded `e`, an unchanged value
    `f`, and `a` a second time."""
    state = _BulkWriteState(**over)
    stored = {
        "a": _row("aaaaaaaa-0000-0000-0000-00000000000a", "a", "A was Friday"),
        "b": _row("aaaaaaaa-0000-0000-0000-00000000000b", "b", "B was Friday"),
        "d": _row("aaaaaaaa-0000-0000-0000-00000000000d", "d", "D", memory_type="definition"),
        "e": _row("aaaaaaaa-0000-0000-0000-00000000000e", "e", "E", status="superseded"),
        "f": _row("aaaaaaaa-0000-0000-0000-00000000000f", "f", "F stays"),
    }
    state.existing_rows = stored
    entries = [
        ("a", "A is Tuesday"),
        ("b", "B is Tuesday"),
        ("c", "C is new"),
        ("d", "D changed"),
        ("e", "E changed"),
        ("f", "F stays"),
        ("a", "A is Wednesday"),
    ]
    for key, value in entries:
        row = stored.get(key)
        mid = row.memory_id if row is not None else "aaaaaaaa-0000-0000-0000-00000000000c"
        mt = row.memory_type if row is not None else "semantic"
        state.memory_rows.append({"memory_key": key, "memory_id": mid, "memory_type": mt})
        state.entry_metas.append((NS(memory_type=mt), _stored(value), [], [], None))
        state.pending.append((len(state.memory_rows) - 1, "", "", ""))
    return state


def test_bulk_retired_texts_takes_each_revised_live_searchable_key_once_capped() -> None:
    def text(value: str, key: str) -> str:
        return embedding_texts("semantic", value, _stored(value), key)[1]

    assert restates.bulk_retired_texts(_batch()) == [
        ("a", text("A was Friday", "a")),
        ("b", text("B was Friday", "b")),
    ]
    assert restates.bulk_retired_texts(_batch(conflict_check_cap=1)) == [
        ("a", text("A was Friday", "a"))
    ]
    assert restates.bulk_retired_texts(_batch(conflict_check_cap=0)) == []


@pytest.mark.parametrize(
    "over",
    [
        {"strict_append": True},
        {"review": True},
        {"namespace_row": {"default_conflict_policy": "append_only"}},
    ],
    ids=["strict_append", "review", "append_only"],
)
def test_bulk_retired_texts_is_empty_for_a_batch_that_probes_nothing(over: dict[str, Any]) -> None:
    assert restates.bulk_retired_texts(_batch(**over)) == []


# ---- a batch's probes (`flag_bulk`)

S2 = "aaaaaaaa-0000-0000-0000-000000000004"  # a second revised row of the batch
LOSER = "aaaaaaaa-0000-0000-0000-000000000005"  # another session's row the batch retired
WINNER = "aaaaaaaa-0000-0000-0000-000000000006"  # the batch's new row of the loser's key
R2 = "aaaaaaaa-0000-0000-0000-000000000007"  # a row that restates S2's replaced value


class _Embedder:
    """Each provider request recorded."""

    dim = 3

    def __init__(self) -> None:
        self.requests: list[list[str]] = []

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.requests.append(list(texts))
        return [[float(i), 1.0, 0.0] for i in range(len(texts))]


@dataclass
class _Probes:
    """The probes a batch read."""

    calls: list[tuple[restates.RestateProbe, set[str]]] = field(default_factory=list)

    @property
    def successors(self) -> list[str]:
        return [p.successor_id for p, _ in self.calls]


@pytest.fixture
def probes(monkeypatch: pytest.MonkeyPatch) -> _Probes:
    seen = _Probes()

    async def read(probe: Any, verdict_peer_ids: Any) -> list[dict[str, Any]]:
        seen.calls.append((probe, set(verdict_peer_ids)))
        return []

    monkeypatch.setattr(restates, "_read_restaters", read)
    return seen


def _revision(table: _Table, retired: memory_repo.MemoryRow, mid: str) -> dict[str, Any]:
    """The batch row that replaced `retired` with `mid`'s value in the table."""
    return memory_repo.build_memory_version_row(table.rows[mid], version=9)


def _bulk_state(table: _Table, *revised: tuple[str, str], cap: int | None = None) -> Any:
    """A batch that revised each (id, replaced value) in `revised` to the table's value of
    that id, and wrote the new key `fresh_key`."""
    state = _BulkWriteState(
        conflict_check_cap=cap,
        floors={"semantic": (0.8, 0.2)},
        namespace_row={"default_conflict_policy": "auto_reinforce"},
    )
    for i, (mid, old) in enumerate(revised):
        retired = table.rows[mid].model_copy(update={"value": old, "value_text": _stored(old)})
        retired = retired.model_copy(update={"content_sha256": f"sha-old-{mid[-1]}"})
        state.existing_rows[retired.memory_key] = retired
        state.memory_rows.append(_revision(table, retired, mid))
        state.retired_vectors[retired.memory_key] = [float(i), 0.5, 0.5]
    fresh = _row("aaaaaaaa-0000-0000-0000-00000000000f", "fresh_key", "A first value")
    state.memory_rows.append(memory_repo.build_memory_version_row(fresh, version=9))
    return state


async def _flag_bulk(
    state: Any, *, marks: Any = (), pairs: Any = (), embedder: Any = None
) -> tuple[int, dict[str, Any]]:
    from server.memory.app.bulk_verdicts import BulkVerdictPlan
    from server.memory.app.search.clock import StageClock

    plan = BulkVerdictPlan()
    plan.conflict_marks = list(marks)
    work: dict[str, Any] = {}
    batch = NS(org="acme", namespace="ops")
    marking = await restates.flag_bulk(
        batch, state, plan, embedder or _Embedder(), StageClock(work), list(pairs)
    )
    return (0 if marking is None else len(await marking)), work


async def test_flag_bulk_probes_revised_rows_only(table: _Table, probes: _Probes) -> None:
    embedder = _Embedder()
    state = _bulk_state(table, (S, OLD))
    # A revision whose replaced text rode no vector (unchanged, a definition) probes nothing.
    state.existing_rows["release_branch_rule"] = table.rows[X]
    state.memory_rows.append(_revision(table, table.rows[X], X))
    _, work = await _flag_bulk(state, marks=[(S, [X])], embedder=embedder)
    ((probe, verdict_peers),) = probes.calls
    assert (probe.successor_id, probe.retired_sha, probe.op) == (S, "sha-old-1", "memory.bulk_set")
    assert probe.retired_embedding == [0.0, 0.5, 0.5] and probe.new_value == _stored(NEW)
    assert (probe.floors, probe.cfg.policy) == ({"semantic": (0.8, 0.2)}, "auto_reinforce")
    assert probe.namespace_row == {"default_conflict_policy": "auto_reinforce"}
    assert verdict_peers == {X}
    assert embedder.requests == []  # the replaced text rode the batch's request
    assert "restates" in work["stage_ms"]


@pytest.mark.parametrize(
    ("held", "reads"),
    [(("semantic", "preference"), []), (("preference",), ["floor"])],
    ids=["both-floors-held", "old-floor-read"],
)
async def test_a_batch_that_retypes_a_key_probes_the_rows_of_its_old_and_new_types(
    table: _Table, held: tuple[str, ...], reads: list[str]
) -> None:
    """As for memory.set: a batch's revision that changes its key's type reads the rows of
    the type the replaced value had and of the new type, each at its type's floor. A floor
    the batch read is not read again, and one it did not is read with the batch's
    namespace row."""
    table.change(S, memory_type="preference")
    table.peers = [_peer(table.rows[R], dist=0.1)]
    state = _bulk_state(table, (S, OLD))
    state.floors = {mt: table.floors[mt] for mt in held}
    key = table.rows[S].memory_key
    retired = state.existing_rows[key].model_copy(update={"memory_type": "semantic"})
    state.existing_rows[key] = retired
    assert (await _flag_bulk(state))[0] == 1
    assert (table.rows[R].status, table.rows[R].conflict_with) == ("conflicted", [S])
    assert [(read["memory_type"], read["max_distance"]) for read in table.peer_reads] == [
        ("semantic", pytest.approx(0.2)),
        ("preference", pytest.approx(0.05)),
    ]
    assert table.reads == [*reads, "allowlist"]  # the allowlist, which a batch does not read


async def test_flag_bulk_probes_rows_the_batch_retires_by_key(
    table: _Table, probes: _Probes
) -> None:
    table.rows[WINNER] = _row(WINNER, "staging_deploy_day", NEW, session_id="s2")
    table.rows[LOSER] = _row(
        LOSER,
        "staging_deploy_day",
        OLD,
        session_id="s1",
        status="superseded",
        superseded_by=WINNER,
    )
    other = "aaaaaaaa-0000-0000-0000-000000000007"  # retired by someone else since
    table.rows[other] = table.rows[LOSER].model_copy(
        update={"memory_id": other, "superseded_by": S}
    )
    state = _bulk_state(table)
    state.memory_rows.append(memory_repo.build_memory_version_row(table.rows[WINNER]))
    embedder = _Embedder()
    pairs = [(LOSER, WINNER), (other, WINNER), (R, "not-in-the-batch")]
    await _flag_bulk(state, pairs=pairs, embedder=embedder)
    # One request after the insert, holding only the loser's text.
    text = embedding_texts("semantic", OLD, _stored(OLD), "staging_deploy_day")[1]
    assert embedder.requests == [[text]]
    ((probe, _),) = probes.calls
    assert (probe.successor_id, probe.retired_sha) == (WINNER, "sha-5")
    assert probe.retired_embedding == [0.0, 1.0, 0.0] and probe.user_id == "-"


async def test_flag_bulk_embeds_and_probes_nothing_for_a_winner_with_no_vector(
    table: _Table, probes: _Probes
) -> None:
    """A batch's row of a type with no vectors disputes nothing, as memory.set's plain
    insert does: the row of another session it retires by key is neither embedded nor
    probed."""
    table.rows[WINNER] = _row(
        WINNER, "staging_deploy_day", NEW, session_id="s2", memory_type="episodic"
    )
    table.rows[LOSER] = _row(
        LOSER,
        "staging_deploy_day",
        OLD,
        session_id="s1",
        status="superseded",
        superseded_by=WINNER,
    )
    state = _bulk_state(table)
    state.memory_rows.append(memory_repo.build_memory_version_row(table.rows[WINNER]))
    embedder = _Embedder()
    await _flag_bulk(state, pairs=[(LOSER, WINNER)], embedder=embedder)
    assert embedder.requests == [] and probes.calls == []


async def test_flag_bulk_caps_revisions_and_retirements_together(
    table: _Table, probes: _Probes
) -> None:
    table.rows[S2] = _row(S2, "release_freeze", "Freezes start on Mondays")
    table.rows[WINNER] = _row(WINNER, "deploy_window", NEW, session_id="s2")
    table.rows[LOSER] = _row(LOSER, "deploy_window", OLD, status="superseded", superseded_by=WINNER)

    def batch(cap: int) -> Any:
        state = _bulk_state(table, (S, OLD), (S2, "Freezes start on Fridays"), cap=cap)
        state.memory_rows.append(memory_repo.build_memory_version_row(table.rows[WINNER]))
        return state

    embedder = _Embedder()
    await _flag_bulk(batch(2), pairs=[(LOSER, WINNER)], embedder=embedder)
    assert probes.successors == [S, S2] and embedder.requests == []
    probes.calls.clear()
    await _flag_bulk(batch(3), pairs=[(LOSER, WINNER)], embedder=embedder)
    assert probes.successors == [S, S2, WINNER] and len(embedder.requests) == 1


async def test_flag_bulk_under_append_only_reads_and_embeds_nothing(
    table: _Table, probes: _Probes
) -> None:
    table.rows[WINNER] = _row(WINNER, "staging_deploy_day", NEW, session_id="s2")
    table.rows[LOSER] = _row(
        LOSER, "staging_deploy_day", OLD, status="superseded", superseded_by=WINNER
    )
    state = _bulk_state(table, (S, OLD))
    state.namespace_row = {"default_conflict_policy": "append_only"}
    state.memory_rows.append(memory_repo.build_memory_version_row(table.rows[WINNER]))
    embedder = _Embedder()
    assert (await _flag_bulk(state, pairs=[(LOSER, WINNER)], embedder=embedder))[0] == 0
    assert probes.calls == [] and embedder.requests == [] and table.events == []


async def test_flag_bulk_never_raises_and_notes_restates_unflagged(
    table: _Table, probes: _Probes, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_: Any, **__: Any) -> dict[str, Any]:
        raise ConnectionError("ClickHouse is down")

    monkeypatch.setattr(memory_repo, "heads_by_ids", down)
    table.rows[WINNER] = _row(WINNER, "staging_deploy_day", NEW, session_id="s2")
    state = _bulk_state(table)
    state.memory_rows.append(memory_repo.build_memory_version_row(table.rows[WINNER]))
    degradations.begin()
    assert (await _flag_bulk(state, pairs=[(LOSER, WINNER)]))[0] == 0
    assert "memory.bulk_set: restates_unflagged (ConnectionError)" in degradations.current()
    assert probes.calls == []


async def test_two_revisions_with_restaters_of_their_own_mark_them_at_once(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each value the batch replaced has a restater of its own: neither mark waits for
    the other. A lock held over every mark of the batch times the first one out."""
    table.rows[S2] = _row(S2, "release_freeze", "Freezes start on Mondays")
    table.rows[R2] = _row(R2, "freeze_note", "On Fridays the release freeze starts")
    by_key = {
        "staging_deploy_day": [_peer(table.rows[R])],
        "release_freeze": [_peer(table.rows[R2])],
    }

    async def peer_rows(**kw: Any) -> list[dict[str, Any]]:
        return [dict(p) for p in by_key[kw["memory_key"]]]

    real_mark = cf.mark_restaters
    both_in = asyncio.Event()
    entered: list[str] = []

    async def mark(**kw: Any) -> cf.MarkedRestaters:
        entered.append(kw["successor_id"])
        if len(entered) == 2:
            both_in.set()
        await asyncio.wait_for(both_in.wait(), timeout=1)
        return await real_mark(**kw)

    monkeypatch.setattr(cf, "peer_rows", peer_rows)
    monkeypatch.setattr(cf, "mark_restaters", mark)
    state = _bulk_state(table, (S, OLD), (S2, "Freezes start on Fridays"))
    assert (await _flag_bulk(state))[0] == 2
    assert (table.rows[R].conflict_with, table.rows[R2].conflict_with) == ([S], [S2])


async def test_two_revisions_that_share_a_restater_mark_it_in_turn(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R restates both values the batch replaced: its two marks run one at a time, so the
    second reads the first's row and R ends naming both successors."""
    table.rows[S2] = _row(S2, "release_freeze", "Freezes start on Mondays")
    real_mark = cf.mark_restaters

    async def mark(**kw: Any) -> cf.MarkedRestaters:
        table.events.append("mark>")
        await asyncio.sleep(0)
        try:
            return await real_mark(**kw)
        finally:
            table.events.append("mark<")

    monkeypatch.setattr(cf, "mark_restaters", mark)
    state = _bulk_state(table, (S, OLD), (S2, "Freezes start on Fridays"))
    n, _ = await _flag_bulk(state)
    assert n == 2
    marks = [e for e in table.events if e.startswith("mark")]
    assert marks == ["mark>", "mark<", "mark>", "mark<"]  # no two marks overlap
    first_mark_ended = table.events.index("mark<")
    assert table.events[:first_mark_ended].count("peers>") == 2  # both probes read first
    assert (table.rows[R].status, table.rows[R].version) == ("conflicted", 5)
    assert sorted(table.rows[R].conflict_with) == sorted([S, S2])
    items = sorted(
        (item for row in table.audit for item in row["subject"]["flagged"]),
        key=lambda item: item["version"],
    )
    assert [(i["memory_id"], i["was_conflicted"], i["version"]) for i in items] == [
        (R, False, 4),
        (R, True, 5),
    ]


async def test_five_revisions_that_share_a_restater_all_mark_it(
    table: _Table, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Five probes of a batch share R: their marks queue on R's key write lock, each
    holding it a while, and all five land."""
    monkeypatch.setattr(settings, "bulk_conflict_check_concurrency", 5)
    others = [f"aaaaaaaa-0000-0000-0000-00000000000{c}" for c in "bcde"]
    for mid in others:
        table.rows[mid] = _row(mid, f"deploy_rule_{mid[-1]}", f"Rule {mid[-1]}, as it is now")
    real_mark = cf.mark_restaters

    async def slow_mark(**kw: Any) -> cf.MarkedRestaters:
        await asyncio.sleep(0.05)  # under R's lock
        return await real_mark(**kw)

    monkeypatch.setattr(cf, "mark_restaters", slow_mark)
    degradations.begin()
    state = _bulk_state(table, (S, OLD), *((mid, f"Rule {mid[-1]}, as it was") for mid in others))
    assert (await _flag_bulk(state))[0] == 5
    assert degradations.current() == []
    assert sorted(table.rows[R].conflict_with) == sorted([S, *others])
    assert table.rows[R].version == 8
