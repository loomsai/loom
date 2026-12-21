"""`document_removals`: a privacy removal records first, then tombstones through the
document funnel; a held document is deferred and stays; a retry writes over the record
it wrote; the state changes keep to `TRANSITIONS`."""

from __future__ import annotations

import itertools
from collections import defaultdict
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.pg_lease import PublicationPending
from server.knowledge.app import document_removals as app
from server.knowledge.app import source_governance, source_rules
from server.knowledge.app.document_state import HeadFacts
from server.knowledge.app.removal_audit import DEFERRED, REMOVED, address_sha256
from server.knowledge.domain.removals import NIL_DOC_ID, Decided, NoHolds, Removal, deferral_id
from server.knowledge.domain.source_rules import Rule, RuleSet, parse_rule
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import document_removals as store
from server.memory.domain.provenance import pipeline_actor_var

ORG, NS = "acme", "team"
DOC_A = "11111111-1111-1111-1111-111111111111"
DOC_B = "22222222-2222-2222-2222-222222222222"
ACTOR = "worker:knowledge-retention"
RETENTION, RULE = Decided("retention"), Decided("rule")


def _head(doc_id: str = DOC_A, *, deleted: bool = False, tags: Sequence[str] = ()) -> HeadFacts:
    return HeadFacts(
        version=1,
        deleted=deleted,
        superseded_at=None,
        user_id="-",
        doc_id=doc_id,
        revision=3,
        metadata={"source_item_type": "slack_thread", "source_modified_at": "2026-11-02T10:00:00Z"},
        tags=tuple(tags) or ("source:tracker",),
    )


class _Holds:
    def __init__(self, held: Mapping[str, tuple[int, ...]]) -> None:
        self.held = held
        self.asked: list[tuple[Any, str]] = []

    def covers(self, names: Any, uri: str) -> tuple[int, ...]:
        self.asked.append((names, uri))
        return self.held.get(uri, ())


class _World:
    def __init__(self) -> None:
        self.heads: dict[str, HeadFacts] = {}
        self.rows: dict[tuple[str, str], dict[str, Any]] = {}
        self.order: dict[tuple[str, str], int] = {}
        self.seq = itertools.count()
        self.tombstoned: list[tuple[list[str], str, str]] = []
        self.audits: list[tuple[str, str, list[dict[str, Any]]]] = []
        self.pending = False

    def records(self, uri: str) -> list[dict[str, Any]]:
        h = address_sha256(uri)
        return [r for (a, _), r in self.rows.items() if a == h]

    def newest_first(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        def key(r: dict[str, Any]) -> tuple[Any, int]:
            return (r["created_at"], self.order[(r["address_sha256"], r["removal_id"])])

        return sorted(rows, key=key, reverse=True)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def head_facts(org: str, ns: str, uris: Sequence[str]) -> dict[str, HeadFacts]:
        return {u: w.heads[u] for u in uris if u in w.heads}

    async def insert(rows: Sequence[Mapping[str, Any]], **_: Any) -> None:
        for r in rows:
            k = (str(r["address_sha256"]), str(r["removal_id"]))
            w.rows[k] = dict(r)
            w.order.setdefault(k, next(w.seq))

    def pick(hashes: Sequence[str], keep: Any) -> dict[str, list[Removal]]:
        out: dict[str, list[Removal]] = defaultdict(list)
        for r in w.newest_first(list(w.rows.values())):
            if r["address_sha256"] in hashes and keep(r):
                out[r["address_sha256"]].append(store.removal(r))
        return out

    async def records_of_cause(org: str, ns: str, hashes: Sequence[str], cause: str, **_: Any):
        open_or_removed = ("candidate", "deferred", "removed")
        found = pick(hashes, lambda r: r["cause"] == cause and r["state"] in open_or_removed)
        return {h: rs[0] for h, rs in found.items()}

    async def latest(org: str, ns: str, hashes: Sequence[str], **_: Any):
        found = pick(hashes, lambda r: r["kind"] == "privacy" and r["state"] != "cancelled")
        return {h: rs[0] for h, rs in found.items()}

    async def removed_records(org: str, ns: str, hashes: Sequence[str], **_: Any):
        return dict(pick(hashes, lambda r: r["state"] in ("removed", "purged")))

    async def stored(org: str, ns: str, keys: Sequence[tuple[str, str]], **_: Any):
        return {k: dict(w.rows[k]) for k in keys if k in w.rows}

    async def removals_where(org: str, ns: str, *, state: str, limit: int, **kw: Any):
        rows = sorted(
            (r for r in w.rows.values() if r["state"] == state),
            key=lambda r: (r["address_sha256"], r["removal_id"]),
        )
        rows = [r for r in rows if not kw.get("change_id") or r["change_id"] == kw["change_id"]]
        return [store.removal(r) for r in rows[:limit]]

    async def bulk_delete(input: Any, *, review_route: str) -> None:
        w.tombstoned.append((list(input.source_uris), review_route, pipeline_actor_var.get()))
        if w.pending:
            raise PublicationPending()

    async def emit_many(event_type: str, *, org: str, namespace: str, actor: str, subjects: list):
        w.audits.append((event_type, actor, subjects))

    monkeypatch.setattr(app.document_state, "head_facts", head_facts)
    for name, fn in {
        "insert": insert,
        "records_of_cause": records_of_cause,
        "latest": latest,
        "removed_records": removed_records,
        "stored": stored,
        "removals_where": removals_where,
    }.items():
        monkeypatch.setattr(store, name, fn)
    monkeypatch.setattr(app.writes, "handle_knowledge_bulk_delete", bulk_delete)
    monkeypatch.setattr("server.knowledge.app.removal_audit.audit.emit_many", emit_many)
    return w


async def _remove(uris: Sequence[str], *, held: Any = None, pass_id: str = "p1", **kw: Any):
    return await app.privacy_remove(
        ORG,
        NS,
        uris,
        cause=kw.pop("cause", "retention"),
        source=None,
        pass_id=pass_id,
        actor=ACTOR,
        held=held or NoHolds(),
        decided=kw.pop("decided", RETENTION),
        **kw,
    )


async def test_a_removal_records_then_tombstones_through_the_funnel(world: _World) -> None:
    world.heads = {"doc://a": _head(), "doc://gone": _head(DOC_B, deleted=True)}
    result = await _remove(["doc://a", "doc://a", "doc://gone", "doc://never"])
    assert result.removed == ["doc://a", "doc://gone"] and result.deferred == []
    (rec,) = world.records("doc://a")
    assert (rec["state"], rec["kind"], rec["cause"], rec["doc_id"]) == (
        "removed",
        "privacy",
        "retention",
        DOC_A,
    )
    assert rec["source_name"] == "tracker" and rec["item_type"] == "slack_thread"
    assert rec["item_time"] == datetime(2026, 11, 2, 10, tzinfo=UTC)
    assert world.records("doc://never") == []
    # a deleted head is recorded and not tombstoned again
    assert world.tombstoned == [(["doc://a"], app.REVIEW_ROUTE, ACTOR)]
    ((event, actor, subjects),) = [a for a in world.audits if a[0] == REMOVED]
    assert actor == ACTOR and len(subjects) == 2
    assert {s["address_sha256"] for s in subjects} == {
        address_sha256("doc://a"),
        address_sha256("doc://gone"),
    }
    assert all("doc://" not in str(s) for s in subjects)


async def test_a_held_document_is_deferred_and_stays(world: _World) -> None:
    world.heads = {"doc://a": _head(tags=("source:tracker", "source:mail")), "doc://b": _head()}
    holds = _Holds({"doc://a": (7, 9)})
    result = await _remove(["doc://a", "doc://b"], held=holds)
    assert result.deferred == ["doc://a"] and result.removed == ["doc://b"]
    assert holds.asked[0] == (["mail", "tracker"], "doc://a")
    (rec,) = world.records("doc://a")
    assert rec["state"] == "deferred" and rec["hold_ids"] == [7, 9]
    assert world.tombstoned == [(["doc://b"], app.REVIEW_ROUTE, ACTOR)]
    assert [a[0] for a in world.audits] == [REMOVED, DEFERRED]


async def test_a_removal_settles_requests_once_with_its_removed_records(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import removal_requests

    seen: list[list[Removal]] = []

    async def after_removals(org: str, ns: str, removals: Sequence[Removal]) -> int:
        seen.append(list(removals))
        return 0

    monkeypatch.setattr(removal_requests, "after_removals", after_removals)
    world.heads = {"doc://a": _head(), "doc://b": _head(DOC_B)}
    await _remove(["doc://a", "doc://b"], held=_Holds({"doc://a": (7,)}))
    ((removed,),) = seen
    assert (removed.source_uri, removed.state, removed.kind) == ("doc://b", "removed", "privacy")


async def test_a_retry_writes_over_its_record(world: _World) -> None:
    world.heads = {"doc://a": _head()}
    await _remove(["doc://a"], held=_Holds({"doc://a": (7,)}))
    (first,) = world.records("doc://a")
    # the hold released: the next pass removes it under the same record
    await _remove(["doc://a"], pass_id="p2")
    (again,) = world.records("doc://a")
    assert again["removal_id"] == first["removal_id"]
    assert again["state"] == "removed" and again["pass_id"] == "p2"
    # a retry of the removed record is the same record too
    await _remove(["doc://a"], pass_id="p3")
    assert [r["removal_id"] for r in world.records("doc://a")] == [first["removal_id"]]


async def test_a_removed_record_of_an_earlier_document_is_left(world: _World) -> None:
    world.heads = {"doc://a": _head(DOC_A)}
    await _remove(["doc://a"])
    world.heads = {"doc://a": _head(DOC_B)}  # the address holds a new document
    await _remove(["doc://a"], pass_id="p2")
    records = world.newest_first(world.records("doc://a"))
    assert [(r["doc_id"], r["pass_id"]) for r in records] == [(DOC_B, "p2"), (DOC_A, "p1")]


async def test_a_pending_publication_is_committed(world: _World) -> None:
    world.heads = {"doc://a": _head()}
    world.pending = True
    result = await _remove(["doc://a"])
    assert result.removed == ["doc://a"] and len(world.tombstoned) == 1


async def test_a_removal_tombstones_a_page_at_a_time(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(app, "TOMBSTONE_PAGE", 2)
    world.heads = {f"doc://{i}": _head() for i in range(5)}
    await _remove([f"doc://{i}" for i in range(5)])
    assert [len(t[0]) for t in world.tombstoned] == [2, 2, 1]


@pytest.mark.parametrize("cause", ["source_retired", "nonsense", ""])
async def test_a_removal_takes_a_privacy_cause(world: _World, cause: str) -> None:
    with pytest.raises(ValueError):
        await _remove(["doc://a"], cause=cause)


async def test_a_revoked_credential_removes_for_privacy(world: _World) -> None:
    world.heads = {"doc://a": _head()}
    result = await _remove(["doc://a"], cause="credential_revoked")
    assert result.removed == ["doc://a"]
    (rec,) = world.records("doc://a")
    assert (rec["kind"], rec["cause"], rec["state"]) == ("privacy", "credential_revoked", "removed")


async def test_a_removal_takes_at_most_its_addresses(world: _World) -> None:
    with pytest.raises(ValueError):
        await _remove([f"doc://{i}" for i in range(app.MAX_ADDRESSES + 1)])
    assert world.rows == {}


async def test_candidates_are_counted_once_and_cancelled_with_their_change(
    world: _World,
) -> None:
    world.heads = {"doc://a": _head(), "doc://b": _head()}
    n = await app.record_candidates(
        ORG,
        NS,
        ["doc://a", "doc://b"],
        cause="rule",
        source=None,
        change_id="c1",
        deletes_at=None,
        decided=RULE,
    )
    assert n == 2
    again = await app.record_candidates(
        ORG,
        NS,
        ["doc://a"],
        cause="rule",
        source=None,
        change_id="c2",
        deletes_at=None,
        decided=RULE,
    )
    assert again == 0  # an open record of the cause stands
    await _remove(["doc://b"], cause="rule", change_id="c1")
    assert await app.cancel_candidates(ORG, NS, "c1") == 1
    assert {r["source_uri"]: r["state"] for r in world.rows.values()} == {
        "doc://a": "cancelled",
        "doc://b": "removed",
    }
    assert await app.removal_of(ORG, NS, "doc://a") is None


async def test_a_held_rule_match_is_deferred_under_its_rule_and_removed_at_release(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule's deferral keeps the rule id of the candidate it writes over
    (another rule's, or none): the release would cancel it while its rule is active, and
    the swept rule never deletes it."""
    world.heads = {"doc://a": _head(), "doc://b": _head()}
    for uri, change_id, rule_id in (("doc://a", "pc_2", "r_3"), ("doc://b", "pc_1", "r_1")):
        await app.record_candidates(
            ORG,
            NS,
            [uri],
            cause="rule",
            source=None,
            change_id=change_id,
            deletes_at=None,
            decided=RULE,
            rule_id=rule_id,
        )
    assert {r["source_uri"]: r["rule_id"] for r in world.rows.values()} == {
        "doc://a": "r_3",
        "doc://b": "r_1",  # another rule's pending change
    }
    held = _Holds({"doc://a": (7,), "doc://b": (7,)})
    await _remove(["doc://a", "doc://b"], cause="rule", rule_id="r_3", held=held)
    deferred = [await app.removal_of(ORG, NS, u) for u in ("doc://a", "doc://b")]
    assert [(r.state, r.rule_id) for r in deferred if r] == [("deferred", "r_3")] * 2

    kind, value, keys = parse_rule("recording", "title_contains", {"text": "salary"}, "")

    async def rules_of(src: KnowledgeSource) -> RuleSet:
        return RuleSet((Rule("r_3", kind, value, keys, "", "", datetime.now(UTC)),))

    monkeypatch.setattr(source_rules, "rules_of", rules_of)
    src = KnowledgeSource(org=ORG, namespace=NS, name="tracker", kind="recording", source_id="s-1")
    verdicts = await source_governance.rule_verdicts(src, [r for r in deferred if r])
    assert set(verdicts.values()) == {"remove"}


@pytest.mark.parametrize(("stored", "want"), [("rule", "rule"), ("", "retention")])
async def test_a_removal_written_over_a_record_keeps_how_it_was_decided(
    world: _World, stored: str, want: str
) -> None:
    """Fails when a removal written over a candidate replaces the mechanism the
    candidate names, or leaves one that names none (written before records named one)
    without the removal's own."""
    world.heads = {"doc://a": _head()}
    await app.record_candidates(
        ORG,
        NS,
        ["doc://a"],
        cause="rule",
        source=None,
        change_id="c1",
        deletes_at=None,
        decided=RULE,
    )
    (candidate,) = world.records("doc://a")
    candidate["mechanism"] = stored
    await _remove(["doc://a"], cause="rule", change_id="c1", decided=RETENTION)
    (rec,) = world.records("doc://a")
    assert (rec["removal_id"], rec["state"]) == (candidate["removal_id"], "removed")
    assert rec["mechanism"] == want


@pytest.mark.retirement_records
async def test_a_pass_s_retirement_never_writes_over_its_privacy_removal(world: _World) -> None:
    """Fails when one pass's retirement record of an address takes the key of the privacy
    record the pass wrote there: the retirement's candidate would hide the privacy
    removal the purge reads."""
    world.heads = {"doc://a": _head()}
    await _remove(["doc://a"], pass_id="p1")
    await app.record_retiring(
        ORG,
        NS,
        ["doc://a"],
        cause="store_retired",
        source_name="tracker",
        pass_id="p1",
        actor=ACTOR,
        decided=Decided("lookup"),
    )
    records = {r["kind"]: (r["removal_id"], r["state"]) for r in world.records("doc://a")}
    assert records.keys() == {"privacy", "restorable"}
    assert records["privacy"][1] == "removed"
    assert records["privacy"][0] != records["restorable"][0]


async def test_set_state_keeps_to_the_transitions(world: _World) -> None:
    world.heads = {"doc://a": _head()}
    await _remove(["doc://a"], held=_Holds({"doc://a": (7,)}))
    deferred = await app.removal_of(ORG, NS, "doc://a")
    assert deferred is not None and deferred.state == "deferred"
    removed_view = Removal(**{**_fields(deferred), "state": "purged"})
    with pytest.raises(ValueError):
        await app.set_state(ORG, NS, [deferred, removed_view], "removed")
    assert world.records("doc://a")[0]["state"] == "deferred"  # nothing written
    await app.set_state(ORG, NS, [deferred], "deferred", hold_ids=[7, 8])
    assert world.records("doc://a")[0]["hold_ids"] == [7, 8]
    await app.set_state(ORG, NS, [deferred], "removed", hold_ids=[1], pass_id="p9")
    rec = world.records("doc://a")[0]
    assert (rec["state"], rec["hold_ids"], rec["pass_id"]) == ("removed", [7, 8], "p9")


def _fields(r: Removal) -> dict[str, Any]:
    return {f: getattr(r, f) for f in Removal.__dataclass_fields__}


async def test_a_restorable_deferral_is_one_record_per_cause(world: _World) -> None:
    world.heads = {"doc://a": _head()}
    for _ in range(2):
        n = await app.defer_restorable(
            ORG,
            NS,
            {"doc://a": (4,)},
            cause="source_retired",
            source_name="tracker",
            pass_id="p",
            actor=ACTOR,
            decided=Decided("source_removed"),
        )
        assert n == 1
    (rec,) = world.records("doc://a")
    assert (rec["kind"], rec["state"], rec["removal_id"]) == (
        "restorable",
        "deferred",
        deferral_id("source_retired"),
    )
    assert [a[0] for a in world.audits] == [DEFERRED, DEFERRED]
    with pytest.raises(ValueError):
        await app.defer_restorable(
            ORG,
            NS,
            {"doc://a": (4,)},
            cause="retention",
            source_name="t",
            pass_id="p",
            actor=ACTOR,
            decided=RETENTION,
        )


async def test_tombstone_again_takes_only_the_document_its_record_removed(
    world: _World,
) -> None:
    world.heads = {
        "doc://same": _head(DOC_A),
        "doc://new": _head(DOC_B),
        "doc://dead": _head(DOC_A, deleted=True),
    }
    records = [
        Removal(
            removal_id=f"r{i}",
            kind="privacy",
            cause="retention",
            state="removed",
            source_name="tracker",
            item_type="slack_thread",
            item_time=None,
            hold_ids=(),
            pass_id="p",
            source_uri=uri,
            doc_id=DOC_A,
        )
        for i, uri in enumerate(["doc://same", "doc://new", "doc://dead"])
    ]
    again = await app.tombstone_again(ORG, NS, records, actor=ACTOR, pass_id="p2")
    assert again == ["doc://same"]
    assert world.tombstoned == [(["doc://same"], app.REVIEW_ROUTE, ACTOR)]
    ((event, _, subjects),) = world.audits
    assert event == REMOVED and subjects[0]["pass_id"] == "p2"


async def test_tombstone_again_matches_any_record_of_the_address(world: _World) -> None:
    """Two records of one address, of two causes and two doc_ids: the one that removed
    the live head's doc_id decides and names the audit row, wherever it is in the list."""
    world.heads = {"doc://a": _head(DOC_A)}
    records = [
        Removal(
            removal_id=f"r-{cause}",
            kind="privacy",
            cause=cause,
            state="removed",
            source_name="tracker",
            item_type="slack_thread",
            item_time=None,
            hold_ids=(),
            pass_id="p",
            source_uri="doc://a",
            doc_id=doc_id,
        )
        for cause, doc_id in (("optout", DOC_A), ("retention", DOC_B))
    ]
    assert await app.tombstone_again(ORG, NS, records, actor=ACTOR, pass_id="p2") == ["doc://a"]
    ((_, _, subjects),) = world.audits
    assert subjects[0]["cause"] == "optout"


async def test_removed_records_are_keyed_by_address(world: _World) -> None:
    world.heads = {"doc://a": _head(), "doc://b": _head(NIL_DOC_ID)}
    await _remove(["doc://a", "doc://b"])
    found = await app.removed_records_of(ORG, NS, ["doc://a", "doc://b", "doc://c"])
    assert sorted(found) == ["doc://a", "doc://b"]
    assert found["doc://b"][0].doc_id == ""  # the zero id reads ''
