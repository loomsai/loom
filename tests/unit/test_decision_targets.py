"""A decision key's state, what a reader may read of it and how a write resolves a
reference to it (`server.memory.app.decision_targets`), over a fake store."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import AuthInsufficientError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory.app import decision_targets as dt
from server.memory.app import upstream
from server.memory.domain.decision_digest import claims_digest, outcome_digest
from server.memory.domain.upstream import Version
from server.memory.store import records, upstream_reads
from server.memory.store.past_time import KeyId
from server.memory.store.records import DecisionRecord, RecordHistory, ScopedRow

T0 = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
NOW = T0 + timedelta(days=1)
NS = "team"
D = "decision:" + "a" * 16
D2 = "decision:" + "b" * 16
D3 = "decision:" + "c" * 16
D4 = "decision:" + "d" * 16
PAYLOAD = {
    "category": "deploy",
    "scenario": "How releases roll out",
    "outcome": "Blue-green",
    "reasoning": "Rollback in seconds.",
    "alternatives": ["canary — rejected: no split"],
}
OWN_A = ReadFilters(scope="own_user", user_id="A", session_id=None)


def ver(key: str, mid: str, minutes: float, *, user: str = "-", **kw: Any) -> Version:
    stamp = T0 + timedelta(minutes=minutes)
    fields: dict[str, Any] = {
        "memory_key": key,
        "memory_id": mid,
        "agent": "a",
        "user_id": user,
        "session_id": "-",
        "version": int(stamp.timestamp() * 1e9),
        "stamped_at": stamp,
        "content_sha256": "h1",
        "actor": "human:ann",
        "memory_type": "decision",
    }
    return Version(**(fields | kw))


def record(key: str, payload: dict[str, Any], *, user: str = "-", **kw: Any) -> DecisionRecord:
    fields: dict[str, Any] = {
        "memory_key": key,
        "record_json": json.dumps(payload),
        "created_at": T0.replace(tzinfo=None),
        "proposed": False,
        "record_id": "r1",
        "identity": ("a", user, "-"),
    }
    return DecisionRecord(**(fields | kw))


def history(payload: dict[str, Any], *, ordinal: int = 1, user: str = "-") -> RecordHistory:
    return RecordHistory(ordinal, json.dumps(payload), T0.replace(tzinfo=None), user, "-", 1)


class Store:
    """The decision rows, records and grants of an org, per namespace."""

    def __init__(self) -> None:
        self.versions: dict[str, list[Version]] = {}
        self.heads: dict[str, dict[KeyId, tuple[str, int]]] = {}
        self.active: dict[str, list[DecisionRecord]] = {}
        self.history: dict[str, dict[str, RecordHistory]] = {}
        self.ids: dict[str, str] = {}
        self.rows: dict[str, dict[str, list[ScopedRow]]] = {}
        self.holders: dict[str, list[str]] = {}
        self.viewer: set[str] = {NS}

    async def read_keys(
        self, org: str, namespace: str, keys: list[str], *, scope: ReadFilters
    ) -> upstream.KeysRead:
        held = [
            v
            for v in self.versions.get(namespace, [])
            if row_in_read_scope(scope, v.user_id, v.session_id)
        ]
        versions = {k: [v for v in held if v.memory_key == k] for k in keys}
        return upstream.KeysRead(versions, set(), dict(self.heads.get(namespace, {})))

    async def record_history(self, org: str, namespace: str, keys: list[str], **_: Any):
        return {k: h for k, h in self.history.get(namespace, {}).items() if k in keys}

    async def active_records(self, org: str, namespace: str, keys: list[str], **_: Any):
        return [r for r in self.active.get(namespace, []) if r.memory_key in keys]

    async def keys_of_ids(self, org: str, namespace: str, ids: list[str], **_: Any):
        return {i: self.ids[i] for i in ids if i in self.ids}

    async def rows_in_scope(
        self, org: str, namespace: str, keys: list[str], *, scope: ReadFilters, **_: Any
    ) -> dict[str, list[ScopedRow]]:
        out: dict[str, list[ScopedRow]] = {}
        for k in keys:
            rows = self.rows.get(namespace, {}).get(k, [])
            if mine := [r for r in rows if row_in_read_scope(scope, r.user_id, r.session_id)]:
                out[k] = mine
        return out

    async def namespaces_holding(self, org: str, key: str, *, limit: int, **_: Any) -> list[str]:
        return self.holders.get(key, [])[:limit]

    async def row_in_scope(self, org: str, namespace: str, *_: Any, **__: Any) -> bool:
        return namespace in self.viewer


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Store:
    s = Store()
    monkeypatch.setattr(upstream, "read_keys", s.read_keys)
    monkeypatch.setattr(records, "decision_record_history", s.record_history)
    monkeypatch.setattr(records, "active_decision_records", s.active_records)
    monkeypatch.setattr(records, "decision_rows_in_scope", s.rows_in_scope)
    monkeypatch.setattr(records, "namespaces_holding", s.namespaces_holding)
    monkeypatch.setattr(upstream_reads, "keys_of_ids", s.keys_of_ids)
    monkeypatch.setattr(dt, "row_in_scope", s.row_in_scope)
    return s


async def state(key: str = D, **kw: Any) -> dt.KeyState:
    found = await dt.key_states("o", NS, [key, "fact/other"], now=NOW, **kw)
    assert set(found) == {key}  # a key that is no decision key is dropped
    return found[key]


async def test_departure_superseded_names_the_successor_key(store: Store) -> None:
    store.versions[NS] = [
        ver(D, "m1", 0),
        ver(D, "m1", 10, status="superseded", superseded_by="m2"),
        ver(D2, "m2", 10),
    ]
    store.ids = {"m2": D2}
    found = await state()
    assert (found.live, found.departure, found.successor_key) == (False, "superseded", D2)
    assert found.changed_at == (T0 + timedelta(minutes=10)).replace(tzinfo=None)
    assert found.exists and not found.lagging


async def test_a_superseded_key_names_no_successor_that_is_not_a_decision_key(
    store: Store,
) -> None:
    store.versions[NS] = [ver(D, "m1", 0), ver(D, "m1", 10, status="superseded", superseded_by="f")]
    store.ids = {"f": "fact/kept"}
    found = await state()
    assert (found.departure, found.successor_key) == ("superseded", "")


async def test_departure_expired_and_retired(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0, valid_to=T0 + timedelta(minutes=5))]
    expired = await state()
    assert (expired.live, expired.departure) == (False, "expired")
    assert expired.changed_at == (T0 + timedelta(minutes=5)).replace(tzinfo=None)
    store.versions[NS] = [
        ver(D, "m1", 0),
        ver(D, "m1", 20, tombstoned_at=T0 + timedelta(minutes=20)),
    ]
    retired = await state()
    assert (retired.live, retired.departure, retired.successor_key) == (False, "retired", "")


async def test_a_key_never_live_has_no_departure(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0, status="proposed")]
    found = await state()
    assert (found.exists, found.live, found.departure) == (True, False, None)


async def test_a_postgres_head_counts_live_and_lagging(store: Store) -> None:
    store.heads[NS] = {("a", "u1", "-", D): ("m9", 99)}
    found = await state()
    assert (found.exists, found.live, found.lagging) == (True, True, True)
    assert (found.last_user_id, found.team_live, found.departure) == ("u1", False, None)


async def test_the_newest_lagging_head_names_the_last_user(store: Store) -> None:
    # Two heads the history lacks: u2's is the newer, whatever the identities' order.
    store.heads[NS] = {("a", "u1", "-", D): ("m1", 50), ("a", "u2", "-", D): ("m2", 90)}
    assert (await state()).last_user_id == "u2"
    # A head newer than the newest live row the history holds names its own user.
    store.versions[NS] = [ver(D, "m3", 0, user="u3")]
    store.heads[NS] = {("a", "u4", "-", D): ("m4", ver(D, "m3", 5).version)}
    found = await state()
    assert (found.live, found.lagging, found.last_user_id) == (True, True, "u4")


async def test_team_row_and_last_user(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0), ver(D, "m2", 5, user="u1")]
    both = await state()
    assert (both.live, both.team_live, both.last_user_id) == (True, True, "u1")
    store.versions[NS] = [
        ver(D, "m2", 5, user="u1"),
        ver(D, "m2", 9, user="u1", status="superseded"),
    ]
    gone = await state()
    assert (gone.live, gone.team_live, gone.last_user_id) == (False, False, "u1")


async def test_a_key_with_no_record_has_no_digest_or_stage(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0)]
    found = await state()
    assert (found.claims, found.outcome, found.stage, found.ordinal) == ("", "", "", 0)
    assert found.changed_at is None and found.digest == ""


async def test_digests_from_the_active_record_and_its_stage(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0)]
    done = PAYLOAD | {"realized_outcome": "Shipped", "success": True}
    store.active[NS] = [record(D, done, proposed=True)]
    store.history[NS] = {D: history(PAYLOAD, ordinal=2)}
    found = await state()
    assert (found.claims, found.outcome) == (claims_digest(done), outcome_digest(done))
    assert found.digest == found.claims + found.outcome and len(found.digest) == 64
    # A proposal with an outcome recorded was acted on.
    assert (found.stage, found.success, found.ordinal) == ("decided", True, 2)
    assert found.changed_at == T0.replace(tzinfo=None)


async def test_digests_from_the_newest_history_when_no_record_is_active(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0), ver(D, "m1", 5, tombstoned_at=T0)]
    store.history[NS] = {D: history(PAYLOAD, ordinal=3)}
    found = await state()
    assert (found.claims, found.outcome) == (claims_digest(PAYLOAD), outcome_digest(PAYLOAD))
    assert (found.stage, found.ordinal, found.success) == ("", 3, None)


async def test_an_erased_key_does_not_exist(store: Store) -> None:
    found = await state()
    assert (found.exists, found.live, found.last_user_id, found.departure) == (
        False,
        False,
        "",
        None,
    )


async def test_fingerprint_moves_with_a_late_lower_version(store: Store) -> None:
    store.versions[NS] = [ver(D, "mA", 20)]
    before = await state()
    # The team row's version was stamped at 12 but reached the history after A's at 20.
    store.versions[NS] = [ver(D, "mA", 20), ver(D, "mB", 12)]
    after = await state()
    assert before.fingerprint != after.fingerprint
    assert max(v.version for v in store.versions[NS]) == ver(D, "mA", 20).version
    assert len(after.fingerprint) == dt.FINGERPRINT_HEX


async def test_fingerprint_ignores_order_and_moves_with_a_record(store: Store) -> None:
    rows = [ver(D, "m1", 0), ver(D, "m1", 5), ver(D, "m2", 7)]
    store.versions[NS] = rows
    store.history[NS] = {D: history(PAYLOAD)}
    first = await state()
    store.versions[NS] = list(reversed(rows))
    assert (await state()).fingerprint == first.fingerprint
    store.history[NS] = {D: history(PAYLOAD, ordinal=2)}
    assert (await state()).fingerprint != first.fingerprint


async def test_key_state_times_are_naive_utc(store: Store) -> None:
    store.versions[NS] = [ver(D, "m1", 0), ver(D, "m1", 10, status="superseded")]
    store.active[NS] = [record(D2, PAYLOAD)]
    store.versions[NS] += [ver(D2, "m2", 10)]
    aware = await dt.key_states("o", NS, [D, D2], now=NOW)
    naive = await dt.key_states("o", NS, [D, D2], now=NOW.replace(tzinfo=None))
    assert aware == naive
    assert all(s.changed_at is not None and s.changed_at.tzinfo is None for s in aware.values())
    assert aware[D].departure == "superseded" and aware[D2].live


async def test_reader_view_is_unreadable_without_the_grant_or_outside_scope(
    store: Store,
) -> None:
    store.rows["other"] = {D: [ScopedRow("-", "-", "human:ann", 1, True)]}
    store.rows[NS] = {D: [ScopedRow("B", "-", "human:bob", 1, True)]}
    store.active[NS] = [record(D, PAYLOAD, user="B")]
    found = await dt.reader_view("o", [("other", D), (NS, D)], scope=OWN_A)
    assert found == {("other", D): dt.ReaderView(False), (NS, D): dt.ReaderView(False)}


async def test_reader_view_names_the_newest_writer_in_scope(store: Store) -> None:
    # D: recorded by ann through agent a, revised by alice (a new version of that row).
    store.rows[NS] = {
        D: [ScopedRow("-", "-", "human:alice", 2, True)],
        D3: [ScopedRow("A", "-", "human:carl", 3, True)],
    }
    store.active[NS] = [record(D, PAYLOAD), record(D3, PAYLOAD, user="A")]
    view = (await dt.reader_view("o", [(NS, D)]))[(NS, D)]
    assert (view.readable, view.writer, view.scenario) == (True, "human:alice", PAYLOAD["scenario"])
    # bob supersedes D with D2: D's row carries its columns forward, D2 is bob's.
    store.rows[NS][D] = [ScopedRow("-", "-", "human:alice", 3, False)]
    store.rows[NS][D2] = [ScopedRow("-", "-", "human:bob", 3, True)]
    store.active[NS] = [record(D2, PAYLOAD), record(D3, PAYLOAD, user="A")]
    store.history[NS] = {D: history(PAYLOAD)}
    found = await dt.reader_view("o", [(NS, D), (NS, D2)])
    assert found[(NS, D)].writer == "human:alice" and found[(NS, D)].stage == ""
    assert found[(NS, D2)].writer == "human:bob" and found[(NS, D2)].stage == "decided"
    # With no row in scope there is no writer.
    narrowed = await dt.reader_view("o", [(NS, D), (NS, D3)], scope=OWN_A)
    assert narrowed[(NS, D)] == dt.ReaderView(False)
    assert narrowed[(NS, D3)].writer == "human:carl"


async def test_reader_view_names_the_newest_version_among_the_rows_in_scope(
    store: Store,
) -> None:
    # The newest version is neither the first row nor the last one listed.
    store.rows[NS] = {
        D4: [
            ScopedRow("-", "-", "human:alice", 2, True),
            ScopedRow("B", "-", "human:carl", 7, True),
            ScopedRow("A", "-", "human:bob", 5, True),
        ]
    }
    store.active[NS] = [record(D4, PAYLOAD, user="A")]
    whole = await dt.reader_view("o", [(NS, D4)], scope=WHOLE_NAMESPACE)
    assert whole[(NS, D4)].writer == "human:carl"
    own = await dt.reader_view("o", [(NS, D4)], scope=OWN_A)
    assert own[(NS, D4)].writer == "human:bob"


async def test_reader_view_withholds_text_whose_writer_is_out_of_scope(store: Store) -> None:
    store.rows[NS] = {D: [ScopedRow("A", "-", "human:a", 1, True)]}
    done = PAYLOAD | {"realized_outcome": "Shipped", "success": False}
    store.active[NS] = [record(D, done, user="B")]
    assert (await dt.reader_view("o", [(NS, D)], scope=OWN_A))[(NS, D)] == dt.ReaderView(False)
    whole = (await dt.reader_view("o", [(NS, D)], scope=WHOLE_NAMESPACE))[(NS, D)]
    assert whole == dt.ReaderView(
        True,
        scenario=PAYLOAD["scenario"],
        outcome=PAYLOAD["outcome"],
        realized_outcome="Shipped",
        success=False,
        stage="decided",
        writer="human:a",
    )


async def test_a_refused_read_scope_reads_nothing(
    store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.versions[NS] = [ver(D, "m1", 0)]
    store.rows[NS] = {D: [ScopedRow("-", "-", "human:ann", 1, True)]}

    def refused() -> ReadFilters:
        raise AuthInsufficientError("no scope")

    monkeypatch.setattr(dt, "request_scope", refused)

    async def reads(ns: str) -> bool:
        return True

    assert await dt.reader_view("o", [(NS, D)]) == {(NS, D): dt.ReaderView(False)}
    found = await dt.resolve_refs("o", [(NS, D)], home_ns=NS, may_read_ns=reads, bare=[(NS, D)])
    assert found == {(NS, D): dt.Resolution("unknown")}
    assert await dt.namespace_hints("o", [D], home_ns=NS, may_read_ns=reads) == {D: ()}


async def test_resolve_refs_codes(store: Store) -> None:
    store.versions[NS] = [
        ver(D, "m1", 0),
        ver(D2, "m2", 0),
        ver(D2, "m2", 10, status="superseded", superseded_by="m1"),
    ]
    store.ids = {"m1": D}
    store.versions["other"] = [ver(D3, "m3", 0)]
    linked = await dt.resolve_refs("o", [(NS, D), ("other", D3)], home_ns=NS, may_read_ns=None)
    assert linked[(NS, D)].code == "linkable" and linked[(NS, D)].state is not None
    assert linked[("other", D3)] == dt.Resolution("own_namespace_only")

    async def reads(ns: str) -> bool:
        return ns == NS

    found = await dt.resolve_refs(
        "o", [(NS, D), (NS, D2), ("other", D3), (NS, D3)], home_ns=NS, may_read_ns=reads
    )
    assert found[(NS, D)].code == "linkable"
    gone = found[(NS, D2)]
    assert (gone.code, gone.successor) == ("not_live", f"{NS}/{D}")
    assert gone.state is not None and gone.state.departure == "superseded"
    assert found[("other", D3)] == dt.Resolution("unknown")
    assert found[(NS, D3)] == dt.Resolution("unknown")


async def test_resolve_refs_judges_the_writers_rows_inside_its_scope(store: Store) -> None:
    store.versions[NS] = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 5, user="A", status="superseded", superseded_by="mT"),
        ver(D, "mB", 0, user="B"),
        ver(D2, "mT", 5),
    ]
    store.ids = {"mT": D2}
    store.heads[NS] = {("a", "A", "-", D3): ("m9", 9)}

    async def reads(ns: str) -> bool:
        return True

    found = await dt.resolve_refs(
        "o", [(NS, D), (NS, D2), (NS, D3)], home_ns=NS, may_read_ns=reads, scope=OWN_A
    )
    # B's live row is outside A's scope: A's own row at D left. The key stays live, so its
    # state has no departure and names no successor.
    assert (found[(NS, D)].code, found[(NS, D)].successor) == ("not_live", "")
    assert found[(NS, D2)] == dt.Resolution("unknown")
    # A head the history does not hold yet is live for its writer.
    assert found[(NS, D3)].code == "linkable"
    assert found[(NS, D3)].state is not None and found[(NS, D3)].state.lagging


async def test_resolve_refs_names_a_successor_only_inside_the_writers_scope(
    store: Store,
) -> None:
    store.versions[NS] = [
        ver(D, "mA", 0, user="A"),
        ver(D, "mA", 5, user="A", status="superseded", superseded_by="mT"),
        ver(D2, "mT", 5),
    ]
    store.ids = {"mT": D2}

    async def reads(ns: str) -> bool:
        return True

    async def resolved(scope: ReadFilters) -> dt.Resolution:
        found = await dt.resolve_refs("o", [(NS, D)], home_ns=NS, may_read_ns=reads, scope=scope)
        return found[(NS, D)]

    # The successor is a team row, outside A's scope.
    withheld = await resolved(OWN_A)
    assert (withheld.code, withheld.successor) == ("not_live", "")
    assert withheld.state is not None and withheld.state.successor_key == D2
    assert (await resolved(WHOLE_NAMESPACE)).successor == f"{NS}/{D2}"
    # Once A holds a row of the successor, A is shown it too.
    store.rows[NS] = {D2: [ScopedRow("A", "-", "human:a", 6, True)]}
    assert (await resolved(OWN_A)).successor == f"{NS}/{D2}"


async def test_unknown_bare_key_names_three_readable_namespaces(store: Store) -> None:
    store.holders[D] = ["n1", "n2", NS, "n3", "n4", "n5"]
    for ns in ("n1", "n2", "n3", "n4", "n5"):
        store.rows[ns] = {D: [ScopedRow("-", "-", "human:ann", 1, True)]}

    async def reads(ns: str) -> bool:
        return ns in (NS, "n2", "n3", "n4", "n5")

    found = await dt.resolve_refs(
        "o", [(NS, D), (NS, D2)], home_ns=NS, may_read_ns=reads, bare=[(NS, D)]
    )
    assert found[(NS, D)] == dt.Resolution("unknown", elsewhere=("n2", "n3", "n4"))
    assert found[(NS, D2)] == dt.Resolution("unknown")


async def test_a_hint_checks_its_candidates_past_the_home_namespace(store: Store) -> None:
    held = [f"n{i:02}" for i in range(dt._HINT_CANDIDATES + 5)]
    store.holders[D] = [NS, *held]
    store.rows = {ns: {D: [ScopedRow("-", "-", "human:ann", 1, ns == held[-1])]} for ns in held}
    store.rows[held[dt._HINT_CANDIDATES - 1]] = {D: [ScopedRow("-", "-", "human:ann", 1, True)]}

    async def reads(ns: str) -> bool:
        return True

    found = await dt.namespace_hints("o", [D], home_ns=NS, may_read_ns=reads)
    # The last candidate checked holds a live row; a holder past the candidates is never read.
    assert found == {D: (held[dt._HINT_CANDIDATES - 1],)}


async def test_namespace_hints_alone(store: Store) -> None:
    store.holders = {D: ["n1", "n2", NS, "n3", "n4"], D2: [NS]}
    store.rows = {
        "n1": {D: [ScopedRow("-", "-", "human:ann", 1, True)]},
        "n2": {D: [ScopedRow("-", "-", "human:ann", 1, True)]},
        "n3": {D: [ScopedRow("-", "-", "human:ann", 1, False)]},  # not live
        "n4": {D: [ScopedRow("-", "-", "human:ann", 1, True)]},
    }

    async def reads(ns: str) -> bool:
        await asyncio.sleep(0)
        return ns != "n2"

    found = await dt.namespace_hints("o", [D, D2, "fact/x"], home_ns=NS, may_read_ns=reads)
    assert found == {D: ("n1", "n4"), D2: ()}
