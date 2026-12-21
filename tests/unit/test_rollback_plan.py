"""namespace.rollback planning: head-state rollback over the
FULL OUTER JOIN of live heads and heads-as-of-T. CH-free."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from server.core.errors import ValidationError
from server.core.past_time import record_bound_ns
from server.memory.domain.rollback import plan_rollback

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")


@pytest.fixture(autouse=True)
def no_retention_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """The namespace has no memory retention window: the handler reads it before the
    history, and `test_namespace_rollback_window.py` holds the cases with one."""
    from server.memory.app import past_time

    async def _none(org: str, namespace: str) -> None:
        return None

    monkeypatch.setattr(past_time, "window_days", _none)


def _r(key: str, now: int, at: int, tomb: int = 0) -> dict:
    return {
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "version_now": now,
        "version_at": at,
        "tombstoned_now": tomb,
    }


def test_the_rollback_bound_is_the_last_ns_of_the_microsecond_and_naive_means_utc() -> None:
    t = datetime(2026, 9, 12, 6, 45, tzinfo=UTC)
    assert record_bound_ns(t) == int(t.timestamp()) * 1_000_000_000 + 999
    assert record_bound_ns(t.replace(tzinfo=None)) == record_bound_ns(t)


async def test_the_plan_reads_versions_up_to_the_end_of_the_microsecond_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A version stamped inside `as_of`'s microsecond is at or below the threshold the
    plan reads with: a floored threshold drops it and reinstates the version before."""
    from server.identity.api.models import NamespaceRollbackInput
    from server.identity.app import namespace_rollback as handler
    from server.memory.app import namespace_rollback as memory_rollback

    as_of = datetime(2026, 3, 4, 10, 0, 0, 123456, tzinfo=UTC)
    stamped = int(as_of.timestamp()) * 1_000_000_000 + 123_456_789  # inside that microsecond
    thresholds: list[int] = []

    async def _earliest(*_a: object, **_k: object) -> int:
        return 1

    async def _rows(org: str, namespace: str, version_at: int, **_k: object) -> list:
        thresholds.append(version_at)
        return []

    async def _published(*_a: object, **_k: object) -> None:
        return None

    monkeypatch.setattr(handler, "get_client", lambda: object())
    monkeypatch.setattr(memory_rollback, "wait_published", _published)
    monkeypatch.setattr(memory_rollback, "earliest_version", _earliest)
    monkeypatch.setattr(memory_rollback, "change_rows", _rows)
    out = await handler.handle_namespace_rollback(
        NamespaceRollbackInput(org="o", namespace="n", as_of=as_of)
    )
    assert thresholds == [out.version_at]
    assert stamped <= out.version_at < stamped + 1_000


def test_reinstate_when_head_moved_after_t() -> None:
    plan = plan_rollback([_r("k", now=300, at=200)])
    assert [a.action for a in plan.reinstate] == ["reinstate"]
    a = plan.reinstate[0]
    assert (a.version_from, a.version_to, a.memory_key) == (300, 200, "k")
    assert plan.remove == [] and plan.changes == 1


def test_remove_when_key_born_after_t_and_live() -> None:
    plan = plan_rollback([_r("k", now=300, at=0)])
    assert [a.action for a in plan.remove] == ["remove"]
    assert plan.remove[0].version_from == 300 and plan.remove[0].version_to == 0


def test_born_after_t_but_already_tombstoned_is_skipped() -> None:
    plan = plan_rollback([_r("k", now=300, at=0, tomb=1)])
    assert plan.changes == 0 and plan.skipped_already_gone == 1


def test_history_without_live_head_is_never_resurrected() -> None:
    # Erasure hard-deletes both tables; a stray version row must not come back.
    plan = plan_rollback([_r("k", now=0, at=200)])
    assert plan.changes == 0 and plan.skipped_no_head == 1


def test_agreeing_versions_are_tolerated_and_ignored() -> None:
    plan = plan_rollback([_r("k", now=200, at=200)])
    assert plan.changes == 0


def test_tombstoned_head_at_t_is_still_reinstated_as_tombstone() -> None:
    # The key was deleted before T and re-created after: rolling back must
    # re-insert the tombstone version, not leave the newer live head.
    plan = plan_rollback([_r("k", now=400, at=250, tomb=0)])
    assert plan.reinstate[0].version_to == 250


def test_plan_orders_reinstate_before_remove_in_sample_order() -> None:
    plan = plan_rollback([_r("b", 300, 0), _r("a", 300, 200), _r("c", 0, 100)])
    assert [a.memory_key for a in plan.reinstate] == ["a"]
    assert [a.memory_key for a in plan.remove] == ["b"]
    assert plan.skipped_no_head == 1
    assert plan.reinstate[0].as_dict()["action"] == "reinstate"


async def test_apply_reinstates_the_historical_row_and_tombstones_the_newborn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The plan's writes: a reinstated key re-emits its version-as-of-T as a new head, a key
    born after T is tombstoned, and each gets a dim-0 embedding stub for the worker."""
    from types import SimpleNamespace

    import server.embedding as embedding
    import server.memory.store as store
    from server.memory.app.namespace_rollback import Applied, apply_rollback

    def _row(key: str, version: int, value: str) -> store.MemoryRow:
        return store.MemoryRow(
            memory_id="11111111-1111-1111-1111-111111111111",
            org="o",
            namespace="n",
            agent="a",
            user_id="-",
            session_id="-",
            memory_key=key,
            memory_type="semantic",
            value=value,
            confidence=0.9,
            version=version,
            pinned=False,
            created_at=datetime(2026, 1, 1),
            expires_at=None,
        )

    async def _fetch(org: str, ns: str, pairs: list[tuple[str, int]], *, ch: object) -> list:
        assert (org, ns, pairs) == ("o", "n", [("old", 200)])
        return [_row("old", 200, "as of T")]

    async def _live_heads(keys: list, **_: object) -> dict:
        return {k: _row(k[-1], 300, "now") for k in keys}

    stubs: list[dict] = []

    async def _stubs(rows: list[dict], *, ch: object) -> None:
        stubs.extend(rows)

    monkeypatch.setattr(store, "fetch_version_rows", _fetch)
    monkeypatch.setattr(store, "memory_rows_by_identity_keys", _live_heads)
    monkeypatch.setattr(store, "insert_embedding_rows", _stubs)
    monkeypatch.setattr(embedding, "get_embedder", lambda: SimpleNamespace(dim=3, model_name="m"))
    inserted: list[dict] = []

    class _CH:
        async def query_all(self, sql: str, params: dict | None = None) -> list:
            return [
                store.build_memory_version_row(row)
                for row in (await _live_heads((params or {}).get("keys", []))).values()
            ]

        async def insert(self, table: str, rows: list[dict], **_: object) -> None:
            assert table == "loom.memory"
            inserted.extend(rows)

    plan = plan_rollback([_r("old", now=300, at=200), _r("new", now=300, at=0)])
    applied = datetime(2026, 2, 1)
    await apply_rollback("o", "n", plan, applied_at=applied, ch=_CH(), applied=Applied())

    by_key = {r["memory_key"]: r for r in inserted}
    assert by_key["old"]["tombstoned_at"] is None and by_key["old"]["version"] > 200
    assert by_key["new"]["tombstoned_at"] == applied
    assert {s["memory_key"]: s["embedding_dim"] for s in stubs} == {"old": 0, "new": 0}


def test_a_reinstated_decision_that_changes_its_set_aside_state_carries_the_prefix() -> None:
    """A decision's set-aside state changes only on a version carrying memory.set_aside's
    prefix, so a rollback across a set-aside or a restore stamps it on the version it
    writes. One that keeps the state, and a hypothesis, whose every version shows its
    state, carry the writer's trace alone."""
    import server.memory.store as store
    from server.memory.app.namespace_rollback import _reinstate_row
    from server.memory.domain.delete_marks import set_aside_trace

    trace, aside = "run:1", ("set-aside:priority", "set-aside-on:2026-12-15")

    def _row(
        version: int, *tags: str, kind: str = "decision", prefixed: bool = False
    ) -> store.MemoryRow:
        return store.MemoryRow(
            memory_id="11111111-1111-1111-1111-111111111111",
            org="o",
            namespace="n",
            agent="a",
            user_id="-",
            session_id="-",
            memory_key="k",
            memory_type=kind,
            value="v",
            confidence=0.9,
            version=version,
            pinned=False,
            created_at=datetime(2026, 1, 1),
            expires_at=None,
            tags=list(tags),
            source_trace=set_aside_trace(trace) if prefixed else trace,
        )

    def written(historical: store.MemoryRow, head: store.MemoryRow) -> str:
        return str(_reinstate_row(historical, head, datetime(2026, 2, 1))["source_trace"])

    # Back to before a set-aside, and back to a set-aside a restore took off since.
    assert written(_row(200), _row(300, *aside, prefixed=True)) == set_aside_trace(trace)
    assert written(_row(250, *aside, prefixed=True), _row(300)) == set_aside_trace(trace)
    # The state the head holds already.
    assert written(_row(250, *aside, prefixed=True), _row(300, *aside, "ops")) == trace
    assert written(_row(200, "ops"), _row(300)) == trace
    hypothesis = _row(200, kind="hypothesis")
    assert written(hypothesis, _row(300, *aside, kind="hypothesis", prefixed=True)) == trace


async def test_the_answer_counts_what_was_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    """A key erased between the plan and the apply is reported skipped, not reinstated,
    in the answer and the audit row."""
    from server.identity.api.models import NamespaceRollbackInput
    from server.identity.app import namespace_rollback as handler
    from server.memory.app import namespace_rollback as memory_rollback

    async def _earliest(*_a: object, **_k: object) -> int:
        return 1

    async def _rows(*_a: object, **_k: object) -> list:
        return [_r("kept", now=300, at=200), _r("erased", now=300, at=200)]

    async def _apply(*_a: object, applied: memory_rollback.Applied, **_k: object) -> None:
        applied.reinstated += 1  # "erased" was erased since the plan

    audited: list[dict] = []

    async def _emit(**kw: object) -> None:
        audited.append(kw["subject"])  # type: ignore[arg-type]

    monkeypatch.setattr(handler, "get_client", lambda: object())
    monkeypatch.setattr(memory_rollback, "earliest_version", _earliest)
    monkeypatch.setattr(memory_rollback, "change_rows", _rows)
    monkeypatch.setattr(memory_rollback, "apply_rollback", _apply)
    monkeypatch.setattr("server.observability.audit.emit", _emit)
    monkeypatch.setattr("server.identity.app.namespace.resolve_subject", lambda: "human:t")
    out = await handler.handle_namespace_rollback(
        NamespaceRollbackInput(org="o", namespace="n", as_of=datetime.now(UTC), dry_run=False)
    )
    assert (out.reinstate, out.skipped_no_head) == (1, 1)
    assert audited[0]["reinstate"] == 1


async def test_a_read_of_many_keys_binds_them_a_field_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A read of many identity keys (long ones, or thousands of them) binds them in
    statements whose key parameter each fits ClickHouse's form field, never one it
    refuses."""
    import server.memory.store as store
    from server.core import pg
    from server.core.ch_params import FIELD_BYTES, format_bind_value

    sent: list[list] = []

    class _CH:
        async def query_all(self, sql: str, params: dict) -> list:
            sent.append(params["keys"])
            return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    keys = [("acme", "prod", "claude", "-", "-", f"project/fact/{i:06d}") for i in range(20000)]
    assert await store.memory_rows_by_identity_keys(keys, ch=_CH(), sequential=True) == {}
    assert len(sent) > 1 and [k for part in sent for k in part] == keys
    assert all(len(format_bind_value(part).encode()) <= FIELD_BYTES for part in sent)


async def test_a_rollback_batch_of_long_keys_reads_its_versions_a_field_at_a_time() -> None:
    """500 pairs of long keys exceed one form field: the version read slices them."""
    import server.memory.store as store
    from server.core.ch_params import FIELD_BYTES, format_bind_value

    sent: list[list] = []

    class _CH:
        async def query_all(self, sql: str, params: dict) -> list:
            sent.append(params["pairs"])
            return []

    pairs = [("project/" + "x" * 400 + f"/{i}", i) for i in range(500)]
    assert await store.fetch_version_rows("o", "n", pairs, ch=_CH()) == []
    assert len(sent) > 1 and [p for part in sent for p in part] == pairs
    assert all(len(format_bind_value(part).encode()) <= FIELD_BYTES for part in sent)


async def test_a_rollback_a_503_cuts_off_is_audited_with_what_landed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Earlier batches are written: the audit row names the rollback that wrote them."""
    from server.identity.api.models import NamespaceRollbackInput
    from server.identity.app import namespace_rollback as handler
    from server.memory.app import namespace_rollback as memory_rollback
    from server.memory.store.pg_memory import AdmissionContendedError

    async def _earliest(*_a: object, **_k: object) -> int:
        return 1

    async def _rows(*_a: object, **_k: object) -> list:
        return [_r("a", now=300, at=200), _r("b", now=300, at=200)]

    async def _apply(*_a: object, applied: memory_rollback.Applied, **_k: object) -> None:
        applied.reinstated += 1  # the first batch landed
        raise AdmissionContendedError("the memory changed while it was read")

    audited: list[dict] = []

    async def _emit(**kw: object) -> None:
        audited.append(kw["subject"])  # type: ignore[arg-type]

    monkeypatch.setattr(handler, "get_client", lambda: object())
    monkeypatch.setattr(memory_rollback, "earliest_version", _earliest)
    monkeypatch.setattr(memory_rollback, "change_rows", _rows)
    monkeypatch.setattr(memory_rollback, "apply_rollback", _apply)
    monkeypatch.setattr("server.observability.audit.emit", _emit)
    monkeypatch.setattr("server.identity.app.namespace.resolve_subject", lambda: "human:t")
    with pytest.raises(AdmissionContendedError):
        await handler.handle_namespace_rollback(
            NamespaceRollbackInput(org="o", namespace="n", as_of=datetime.now(UTC), dry_run=False)
        )
    assert [(a["reinstate"], a["completed"]) for a in audited] == [(1, False)]

    async def _nothing(*_a: object, applied: memory_rollback.Applied, **_k: object) -> None:
        raise AdmissionContendedError("the memory changed while it was read")

    audited.clear()
    monkeypatch.setattr(memory_rollback, "apply_rollback", _nothing)
    with pytest.raises(AdmissionContendedError):
        await handler.handle_namespace_rollback(
            NamespaceRollbackInput(org="o", namespace="n", as_of=datetime.now(UTC), dry_run=False)
        )
    assert audited == []  # nothing landed, nothing to audit


@pytest.mark.parametrize("dry_run", [True, False])
async def test_the_plan_is_read_after_the_namespace_is_published(
    monkeypatch: pytest.MonkeyPatch, dry_run: bool
) -> None:
    """Under Postgres a write answers at its commit: the plan's first read of ClickHouse's
    history waits until it holds the memory rows the namespace committed, and for a
    rollback that applies its search documents too, whose marks the stubs keep."""
    from server.identity.api.models import NamespaceRollbackInput
    from server.identity.app import namespace_rollback as handler
    from server.memory.app import namespace_rollback as memory_rollback
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    order: list[str] = []

    async def _admit(org: str, namespaces: list[str], **kw: object) -> bool:
        order.append(f"admit {namespaces} owed={kw.get('owed')}")
        return False

    async def _earliest(*_a: object, **_k: object) -> int:
        order.append("earliest")
        return 0

    monkeypatch.setattr(pg_validation, "admit", _admit)
    monkeypatch.setattr(handler, "get_client", lambda: object())
    monkeypatch.setattr(memory_rollback, "earliest_version", _earliest)
    with pytest.raises(ValidationError):
        await handler.handle_namespace_rollback(
            NamespaceRollbackInput(org="o", namespace="n", as_of=datetime.now(UTC), dry_run=dry_run)
        )
    owed = pg_memory.MEMORY_ROW if dry_run else pg_memory.SEARCHED
    assert order == [f"admit ['n'] owed={owed}", "earliest"]


# ------------------------------------------------- a required regression suite

_SUITE, _PREFIX = "finance", "metric/"


class _History:
    """A namespace's version history and heads as the rollback reads them, with a
    required suite over `metric/` that holds every text no result is recorded for."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, required: bool = True) -> None:
        import server.memory.store as store
        from server.knowledge.domain import suites
        from server.memory.app import suite_holds
        from server.memory.domain.suite_gate import Check, SuiteAnswer
        from server.memory.store import suite_gate

        self.versions: dict[tuple[str, int], store.MemoryRow] = {}
        self.heads: dict[str, store.MemoryRow] = {}
        self.cover_reads = 0
        self.version_reads: list[int] = []
        self.suite_reads: list[list[str]] = []
        # The content hashes a result set satisfies, and the keys the suite holds at the
        # commit only (a requirement published after the plan's read).
        self.satisfied: set[str] = set()
        self.late: set[str] = set()

        async def _cover(org: str, namespace: str, *, ch: object) -> suite_holds.Cover:
            self.cover_reads += 1
            if not required:
                return suite_holds.Cover()
            return suite_holds.Cover(
                suites.coverage([(_SUITE, [], [_PREFIX])]), frozenset({_SUITE})
            )

        async def _reader(org: str, namespace: str, pairs: list, ch: object) -> SuiteAnswer:
            self.suite_reads.append([key for key, _ in pairs])
            named = [(org, namespace, key, sha) for key, sha in pairs]
            return SuiteAnswer(
                frozenset(named),
                {
                    p: Check(_SUITE, 4, "satisfied" if p[3] in self.satisfied else "missing")
                    for p in named
                    if (p[2].startswith(_PREFIX) and required) or p[2] in self.late
                },
            )

        async def _versions(org: str, ns: str, pairs: list, *, ch: object) -> list:
            self.version_reads.append(len(pairs))
            # Newest key first: the answer's order is the plan's, not this read's.
            return [self.versions[p] for p in reversed(pairs) if p in self.versions]

        async def _heads(keys: list, **_: object) -> dict:
            return {k: self.heads[k[-1]] for k in keys if k[-1] in self.heads}

        async def _nothing(*_a: object, **_k: object) -> None:
            return None

        async def _no_marks(*_a: object, **_k: object) -> dict:
            return {}

        monkeypatch.setattr(suite_holds, "required_cover", _cover)
        monkeypatch.setattr(suite_gate, "_reader", _reader)
        monkeypatch.setattr(store, "fetch_version_rows", _versions)
        monkeypatch.setattr(store, "memory_rows_by_identity_keys", _heads)
        monkeypatch.setattr(store, "insert_embedding_rows", _nothing)
        monkeypatch.setattr(store, "conflict_marks", _no_marks)

    def key(self, key: str, was: object, now: object = "now", **was_over: object) -> dict:
        """A key whose version 200 held `was` and whose head holds `now`; the plan row."""
        self.versions[(key, 200)] = _memory(key, 200, was, **was_over)
        self.heads[key] = _memory(key, 300, now)
        return _r(key, now=300, at=200)


def _memory(key: str, version: int, value: object, **over: object):  # type: ignore[no-untyped-def]
    import server.memory.store as store

    fields: dict = {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": value,
        "confidence": 0.9,
        "version": version,
        "pinned": False,
        "created_at": datetime(2026, 1, 1),
        "expires_at": None,
        **over,
    }
    return store.MemoryRow(**fields)


def _rollback(monkeypatch: pytest.MonkeyPatch, rows: list[dict], ch: object = None) -> list[dict]:
    """Serve `rows` as the plan's change rows to the handler. Returns the audit rows."""
    from server.identity.app import namespace_rollback as handler
    from server.memory.app import namespace_rollback as memory_rollback

    async def _earliest(*_a: object, **_k: object) -> int:
        return 1

    async def _rows(*_a: object, **_k: object) -> list:
        return rows

    audited: list[dict] = []

    async def _emit(**kw: object) -> None:
        audited.append(kw["subject"])  # type: ignore[arg-type]

    monkeypatch.setattr(handler, "get_client", lambda: ch or object())
    monkeypatch.setattr(memory_rollback, "earliest_version", _earliest)
    monkeypatch.setattr(memory_rollback, "change_rows", _rows)
    monkeypatch.setattr("server.observability.audit.emit", _emit)
    monkeypatch.setattr("server.identity.app.namespace.resolve_subject", lambda: "human:t")
    return audited


def _input(*, dry_run: bool):  # type: ignore[no-untyped-def]
    from server.identity.api.models import NamespaceRollbackInput

    return NamespaceRollbackInput(org="o", namespace="n", as_of=datetime.now(UTC), dry_run=dry_run)


@pytest.mark.suite_gate
async def test_the_plan_names_the_keys_a_required_suite_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a dry run does not say which reinstated keys a required suite holds,
    lists more than 50, miscounts them, or lists them in another order than the plan's."""
    from server.core.hashing import sha256_value
    from server.identity.app import namespace_rollback as handler

    history = _History(monkeypatch)
    keys = [f"{_PREFIX}{i:02d}" for i in range(51)]
    rows = [history.key(k, f"{k} as of T") for k in keys]
    rows.append(history.key("notes/owner", "an uncovered key"))
    _rollback(monkeypatch, rows)

    out = await handler.handle_namespace_rollback(_input(dry_run=True))

    assert (out.reinstate, out.held_total) == (52, 51)
    assert [h.memory_key for h in out.held] == keys[:50]
    first = out.held[0]
    assert (first.suite, first.revision, first.state) == (_SUITE, 4, "missing")
    assert (first.passed, first.failed, first.unavailable) == (0, 0, 0)
    assert first.content_sha256 == sha256_value(f"{keys[0]} as of T")
    # The covered keys only, in one slice: the uncovered key's history is not read.
    assert history.version_reads == [51]


@pytest.mark.suite_gate
async def test_an_applied_rollback_with_a_held_key_writes_nothing_and_no_audit_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an apply whose plan holds a key in its last position reaches the
    writes (its earlier batches would land), or leaves an audit row for a rollback that
    wrote nothing. The same plan is applied once results exist for the held text."""
    from server.core.errors import ChecksRequiredError
    from server.core.hashing import sha256_value
    from server.identity.app import namespace_rollback as handler
    from server.memory.app import namespace_rollback as memory_rollback

    history = _History(monkeypatch)
    rows = [history.key("notes/owner", "as of T"), history.key(f"{_PREFIX}net", "net as of T")]
    audited = _rollback(monkeypatch, rows)
    applies: list[int] = []

    async def _apply(*_a: object, applied: memory_rollback.Applied, **_k: object) -> None:
        applies.append(1)
        applied.reinstated += 2

    monkeypatch.setattr(memory_rollback, "apply_rollback", _apply)
    with pytest.raises(ChecksRequiredError) as refused:
        await handler.handle_namespace_rollback(_input(dry_run=False))
    assert (applies, audited) == ([], [])
    assert refused.value.status_code == 409
    assert refused.value.extra["held_total"] == 1
    assert [h["memory_key"] for h in refused.value.extra["held"]] == [f"{_PREFIX}net"]

    history.satisfied.add(sha256_value("net as of T"))
    out = await handler.handle_namespace_rollback(_input(dry_run=False))
    assert (applies, out.reinstate, out.held, out.held_total) == ([1], 2, [], 0)
    assert [a["completed"] for a in audited] == [True]


@pytest.mark.suite_gate
async def test_a_reinstated_tombstone_a_redacted_version_and_a_removal_are_not_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a rollback that serves no new text under a covered key is held: a
    version reinstated as a tombstone, a redacted version, and a key that is removed."""
    from server.memory.app import namespace_rollback as memory_rollback

    history = _History(monkeypatch)
    at = datetime(2026, 1, 2)
    rows = [
        history.key(f"{_PREFIX}deleted", "gone at T", tombstoned_at=at),
        history.key(f"{_PREFIX}redacted", "", redacted_at=at),
        _r(f"{_PREFIX}born_later", now=300, at=0),
        history.key(f"{_PREFIX}held", "held at T"),
    ]
    plan = plan_rollback(rows)
    assert (len(plan.reinstate), len(plan.remove)) == (3, 1)

    held = await memory_rollback.held_by_suite("o", "n", plan, ch=object())

    assert [h.memory_key for h in held] == [f"{_PREFIX}held"]


@pytest.mark.suite_gate
async def test_a_version_whose_text_the_key_serves_is_not_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a reinstated version that restates what its key serves now (a pin or a
    tag was written since) is held, or when one erased since the plan is listed."""
    from server.memory.app import namespace_rollback as memory_rollback

    history = _History(monkeypatch)
    rows = [
        history.key(f"{_PREFIX}same", "unchanged text", now="unchanged text"),
        history.key(f"{_PREFIX}erased", "erased since the plan"),
    ]
    del history.heads[f"{_PREFIX}erased"]

    assert await memory_rollback.held_by_suite("o", "n", plan_rollback(rows), ch=object()) == []
    # Asked about the one row that would be served over a head; it restates the head.
    assert history.suite_reads == [[f"{_PREFIX}same"]]


@pytest.mark.suite_gate
async def test_a_namespace_with_no_required_suite_reads_no_historical_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the check costs a namespace with no required suite more than the one
    cover read, or when a plan that only removes keys reads the suites at all."""
    from server.identity.app import namespace_rollback as handler
    from server.memory.app import namespace_rollback as memory_rollback

    history = _History(monkeypatch, required=False)
    rows = [history.key(f"{_PREFIX}net", "as of T")]
    _rollback(monkeypatch, rows)

    out = await handler.handle_namespace_rollback(_input(dry_run=True))

    assert (out.reinstate, out.held, out.held_total) == (1, [], 0)
    assert (history.cover_reads, history.version_reads, history.suite_reads) == (1, [], [])

    removes = plan_rollback([_r(f"{_PREFIX}born_later", now=300, at=0)])
    assert await memory_rollback.held_by_suite("o", "n", removes, ch=object()) == []
    assert history.cover_reads == 1


@pytest.mark.suite_gate
async def test_a_high_row_is_listed_without_its_hash(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when the plan, or the refusal of its apply, serves the content hash of a
    held row graded `high`: the request carried no value."""
    from server.core.errors import ChecksRequiredError
    from server.identity.app import namespace_rollback as handler

    history = _History(monkeypatch)
    _rollback(monkeypatch, [history.key(f"{_PREFIX}net", "a secret", sensitivity="high")])

    out = await handler.handle_namespace_rollback(_input(dry_run=True))
    assert [(h.memory_key, h.content_sha256) for h in out.held] == [(f"{_PREFIX}net", "")]
    with pytest.raises(ChecksRequiredError) as refused:
        await handler.handle_namespace_rollback(_input(dry_run=False))
    assert [h["content_sha256"] for h in refused.value.extra["held"]] == [""]


@pytest.mark.suite_gate
async def test_the_refusal_of_a_high_row_names_the_read_of_the_version_it_reinstates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the refusal sends the caller to `memory.get_by_id` for the hash of a
    held `high` row: that reads the key's head, whose text is not the text held, so
    results recorded under its hash never release the rollback."""
    from server.core.errors import ChecksRequiredError
    from server.identity.app import namespace_rollback as handler

    history = _History(monkeypatch)
    _rollback(monkeypatch, [history.key(f"{_PREFIX}net", "a secret", sensitivity="high")])

    with pytest.raises(ChecksRequiredError) as refused:
        await handler.handle_namespace_rollback(_input(dry_run=False))

    assert "memory.get_by_id" not in refused.value.message
    assert (
        "read the key's newest version at or before the rollback's instant with "
        "memory.history (its `until`) for its content hash"
    ) in refused.value.message


@pytest.mark.suite_gate
async def test_suites_that_cannot_be_read_refuse_the_plan(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a dry run answers a plan with an empty `held` while the suites could
    not be read: the plan cannot say what is held."""
    from server.core.errors import BackendUnavailableError
    from server.identity.app import namespace_rollback as handler
    from server.memory.app import suite_holds

    history = _History(monkeypatch)
    _rollback(monkeypatch, [history.key(f"{_PREFIX}net", "as of T")])

    async def _down(*_a: object, **_k: object) -> suite_holds.Cover:
        raise ConnectionError("no replica answered")

    monkeypatch.setattr(suite_holds, "required_cover", _down)
    for dry_run in (True, False):
        with pytest.raises(BackendUnavailableError, match="could not be read; nothing was written"):
            await handler.handle_namespace_rollback(_input(dry_run=dry_run))


@pytest.mark.suite_gate
async def test_a_refusal_at_a_later_batch_is_audited_with_what_landed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A requirement published after the plan's read is met at the commit. Fails when
    the batch that holds the key is written, when the batch before it is undone or goes
    unaudited, or when the audit row says the rollback completed."""
    from types import SimpleNamespace

    import server.embedding as embedding
    import server.memory.store as store
    from server.core.errors import ChecksRequiredError
    from server.identity.app import namespace_rollback as handler
    from server.memory.app.namespace_rollback import _INSERT_BATCH

    history = _History(monkeypatch, required=False)
    keys = [f"notes/{i:04d}" for i in range(_INSERT_BATCH + 1)]
    rows = [history.key(k, f"{k} as of T") for k in keys]
    history.late.add(keys[-1])
    inserted: list[str] = []

    class _CH:
        async def query_all(self, sql: str, params: dict | None = None) -> list:
            return [
                store.build_memory_version_row(history.heads[k[-1]])
                for k in (params or {}).get("keys", [])
            ]

        async def insert(self, table: str, written: list[dict], **_: object) -> None:
            assert table == "loom.memory"
            inserted.extend(r["memory_key"] for r in written)

    audited = _rollback(monkeypatch, rows, ch=_CH())
    monkeypatch.setattr(embedding, "get_embedder", lambda: SimpleNamespace(dim=3, model_name="m"))

    with pytest.raises(ChecksRequiredError) as refused:
        await handler.handle_namespace_rollback(_input(dry_run=False))

    assert [h["memory_key"] for h in refused.value.extra["held"]] == [keys[-1]]
    # The held text is an earlier version here too: the refusal names the read of it.
    assert refused.value.hash_read == ChecksRequiredError.ROLLED_BACK_ROW_READ
    assert sorted(inserted) == keys[:_INSERT_BATCH]
    assert [(a["reinstate"], a["completed"]) for a in audited] == [(_INSERT_BATCH, False)]
