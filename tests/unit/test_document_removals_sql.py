"""`loom.document_removals` statements, run as real SQL on clickhouse-local: the reads a
removal, the restore and the purge worker make, and the delete of finished records,
which takes every version of a key older than its selection's cut and leaves a version
written since."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain.removals import (
    NIL_DOC_ID,
    Decided,
    deferral_id,
    listing_digest,
    removal_id_for,
)
from server.knowledge.store import document_removals as store
from tests.unit import schema_ddl
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ORG, NS = "acme", "team"
DOC = "11111111-1111-1111-1111-111111111111"

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _row(uri: str, state: str, *, days_ago: float = 0, **over: Any) -> dict[str, Any]:
    at = datetime.now(UTC) - timedelta(days=days_ago)
    return {
        "org": ORG,
        "namespace": NS,
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "address_sha256": address_sha256(uri),
        "removal_id": removal_id_for("p1", uri),
        "source_uri": uri,
        "doc_id": DOC,
        "kind": "privacy",
        "cause": "retention",
        "state": state,
        "source_name": "tracker",
        "item_type": "other_document",
        "item_time": None,
        "hold_ids": [],
        "change_id": "",
        "rule_id": "",
        "pass_id": "p1",
        "deletes_at": None,
        "actor": "worker:test",
        "created_at": at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "changed_at": at.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3],
        "mechanism": "retention",
        "listing_count": 0,
        "listing_digest": "",
        "profile_digest": "",
        **over,
    }


async def _versions(ch: KeptCH, *rows: dict[str, Any]) -> None:
    """Each row a new version of its key, in order."""
    for r in rows:
        await store.insert([r], ch=ch)


async def _count(ch: KeptCH, *, final: bool = False) -> int:
    row = await ch.query_one(
        f"SELECT count() AS n FROM loom.document_removals{' FINAL' if final else ''}"
    )
    return int(row["n"])


@pytest.fixture
def kept(tmp_path: Path) -> KeptCH:
    return KeptCH(tmp_path, ddl("document_removals"))


@needs_clickhouse
async def test_a_key_finished_121_days_ago_goes_with_every_version(kept: KeptCH) -> None:
    await _versions(
        kept,
        _row("doc://a", "candidate", days_ago=123),
        _row("doc://a", "removed", days_ago=122),
        _row("doc://a", "purged", days_ago=121),
    )
    cut, keys = await store.expired_finished_keys(ch=kept)
    assert [(k.org, k.namespace, k.address_sha256) for k in keys] == [
        (ORG, NS, address_sha256("doc://a"))
    ]
    sent = await store.delete_finished(
        ORG, NS, [(k.address_sha256, k.removal_id) for k in keys], cut=cut, ch=kept
    )
    assert sent == 1
    assert await _count(kept) == 0 and await _count(kept, final=True) == 0


@needs_clickhouse
async def test_a_retirement_candidate_a_crash_left_is_finished_after_120_days(
    kept: KeptCH,
) -> None:
    """Fails when the candidate a retirement wrote before a crash, which nothing settles
    once its pass is over, is kept for good, or one of a pass still running goes."""
    retiring = {"kind": "restorable", "cause": "store_retired"}
    await _versions(
        kept,
        _row("doc://a", "candidate", days_ago=121, **retiring),
        _row("doc://b", "candidate", days_ago=0, removal_id="b1", **retiring),
    )
    _, keys = await store.expired_finished_keys(ch=kept)
    assert [k.address_sha256 for k in keys] == [address_sha256("doc://a")]


@needs_clickhouse
async def test_a_key_finished_119_days_ago_stays(kept: KeptCH) -> None:
    await _versions(
        kept,
        _row("doc://a", "removed", days_ago=125),
        _row("doc://a", "purged", days_ago=119),
        _row("doc://b", "cancelled", days_ago=119, removal_id="c"),
        # a restorable deferral the hold still keeps is not finished, however old
        _row("doc://c", "deferred", days_ago=200, kind="restorable", removal_id="hold:x"),
    )
    _, keys = await store.expired_finished_keys(ch=kept)
    assert keys == []
    assert await _count(kept) == 4


@needs_clickhouse
async def test_a_key_deferred_again_after_its_selection_keeps_its_new_version(
    kept: KeptCH,
) -> None:
    held = {
        "kind": "restorable",
        "cause": "source_retired",
        "removal_id": deferral_id("source_retired"),
    }
    await _versions(
        kept,
        _row("doc://a", "deferred", days_ago=130, **held),
        _row("doc://a", "removed", days_ago=121, **held),
    )
    cut, keys = await store.expired_finished_keys(ch=kept)
    assert len(keys) == 1
    await _versions(kept, _row("doc://a", "deferred", **held))  # the hold came back
    await store.delete_finished(
        ORG, NS, [(k.address_sha256, k.removal_id) for k in keys], cut=cut, ch=kept
    )
    assert await _count(kept) == 1
    (left,) = await kept.query_all("SELECT state FROM loom.document_removals FINAL")
    assert left["state"] == "deferred"


@needs_clickhouse
async def test_the_reads_answer_each_address_and_state(kept: KeptCH) -> None:
    await _versions(
        kept,
        _row("doc://a", "removed", days_ago=3),
        _row("doc://a", "purged", days_ago=2),
        _row("doc://a", "candidate", days_ago=1, removal_id="newer", cause="rule"),
        _row("doc://b", "deferred", removal_id="b1", hold_ids=[7, 9], doc_id=NIL_DOC_ID),
        _row("doc://c", "removed", removal_id="c1", namespace="other"),
        _row("doc://d", "cancelled", removal_id="d1"),
        # A source's retirement after the privacy records: not what a request waits on.
        _row("doc://a", "candidate", removal_id="r1", kind="restorable", cause="store_retired"),
        _row("doc://e", "candidate", removal_id="e1", kind="restorable", cause="store_retired"),
    )
    a, b, d, e = (address_sha256(u) for u in ("doc://a", "doc://b", "doc://d", "doc://e"))
    latest = await store.latest(ORG, NS, [a, b, d, e], ch=kept)
    assert latest[a].removal_id == "newer" and latest[b].hold_ids == (7, 9)
    assert latest[b].doc_id == "" and d not in latest and e not in latest
    by_cause = await store.records_of_cause(ORG, NS, [a], "retention", ch=kept)
    assert a not in by_cause  # purged: no record of the cause to write over
    removed = await store.removed_records(ORG, NS, [a, b], ch=kept)
    assert [(r.state, r.address_sha256) for r in removed[a]] == [("purged", a)]
    assert b not in removed
    page = await store.removals_where(ORG, NS, state="deferred", limit=10, ch=kept)
    assert [r.source_uri for r in page] == ["doc://b"]
    assert (
        await store.removals_where(
            ORG, NS, state="deferred", source_name="other", limit=10, ch=kept
        )
        == []
    )
    with pytest.raises(ValueError):
        await store.removals_where(ORG, NS, state="deferred", limit=store.WHERE_MAX + 1)
    assert await store.deferred_uris(ORG, NS, source_name="tracker", ch=kept) == {"doc://b"}
    assert list(await store.deferred_namespaces(ch=kept)) == [(ORG, NS)]
    due = await store.due_for_purge(("", "", "", ""), 10, ch=kept)
    assert [(org, ns, r.source_uri) for org, ns, r in due] == [(ORG, "other", "doc://c")]
    assert await store.oldest_removed_age_s(ch=kept) < 60


@needs_clickhouse
async def test_retirements_of_an_address_never_crowd_out_its_privacy_removal(
    kept: KeptCH,
) -> None:
    """Fails when the bound on an address's removed records counts both kinds together:
    a source writes a restorable record per retirement, so enough of them newer than a
    privacy removal would hide it from every reader of `privacy_removal`."""
    retired = {"kind": "restorable", "cause": "store_retired", "mechanism": "lookup"}
    count = store.REMOVED_PER_ADDRESS + 1
    await _versions(
        kept,
        _row("doc://a", "purged", days_ago=count + 1),
        *(
            _row("doc://a", "removed", days_ago=n, removal_id=f"r{n}", **retired)
            for n in range(count)
        ),
    )
    a = address_sha256("doc://a")
    records = (await store.removed_records(ORG, NS, [a], ch=kept))[a]
    kinds = [r.kind for r in records]
    assert kinds == ["restorable"] * store.REMOVED_PER_ADDRESS + ["privacy"]
    assert records[-1].state == "purged"


@needs_clickhouse
async def test_a_rewrite_carries_every_column(kept: KeptCH) -> None:
    await _versions(kept, _row("doc://a", "removed", rule_id="r1", change_id="c1"))
    (record,) = (await store.removed_records(ORG, NS, [address_sha256("doc://a")], ch=kept))[
        address_sha256("doc://a")
    ]
    assert await store.rewrite(
        ORG, NS, [record], state="purged", hold_ids=None, pass_id="p2", ch=kept
    ) == {(record.address_sha256, record.removal_id)}
    (row,) = await kept.query_all(
        "SELECT state, rule_id, change_id, pass_id, toString(doc_id) AS doc_id"
        " FROM loom.document_removals FINAL"
    )
    assert row == {
        "state": "purged",
        "rule_id": "r1",
        "change_id": "c1",
        "pass_id": "p2",
        "doc_id": DOC,
    }


@needs_clickhouse
async def test_a_record_another_writer_moved_since_its_read_is_left(kept: KeptCH) -> None:
    """A cancellation that read the record as a candidate does not undo the removal
    written over it since."""
    await _versions(kept, _row("doc://a", "candidate"))
    (candidate,) = await store.removals_where(ORG, NS, state="candidate", limit=10, ch=kept)
    await _versions(kept, _row("doc://a", "removed"))
    written = await store.rewrite(
        ORG, NS, [candidate], state="cancelled", hold_ids=None, pass_id=None, ch=kept
    )
    assert written == set()
    (row,) = await kept.query_all("SELECT state FROM loom.document_removals FINAL")
    assert row == {"state": "removed"}


def test_a_rewrite_in_the_same_state_keeps_when_the_record_entered_it() -> None:
    row = _row("doc://a", "removed", days_ago=2)
    assert store.rewritten(row, state="removed", pass_id="p2")["changed_at"] == row["changed_at"]
    moved = store.rewritten(row, state="purged")["changed_at"]
    assert moved != row["changed_at"] and moved > datetime.now(UTC) - timedelta(minutes=1)


def test_the_table_has_no_ttl() -> None:
    assert schema_ddl.ttl("document_removals") is None


def test_a_new_record_and_a_rewrite_carry_every_column_but_the_version() -> None:
    """FINAL serves a key's newest row whole: a column a row leaves out lands its DEFAULT
    over the stored value. `insert` adds the version."""
    from server.knowledge.app.document_removals import _new_row

    schema = set(schema_ddl.column_names("document_removals", materialized=False))
    row = _new_row(
        ORG,
        NS,
        "doc://a",
        removal_id="r",
        kind="privacy",
        cause="retention",
        state="removed",
        head=None,
        source_name="",
        hold_ids=(),
        pass_id="p",
        actor="system:test",
        decided=Decided("retention"),
    )
    assert set(row) == set(store._STORED) == schema - {"version"}


def test_a_record_carries_how_its_removal_was_decided() -> None:
    from server.knowledge.app.document_removals import _new_row

    digest = listing_digest(["b", "a"])
    decided = Decided("listing", 2, digest, "ab" * 32)
    row = _new_row(
        ORG,
        NS,
        "doc://a",
        removal_id="r",
        kind="restorable",
        cause="store_retired",
        state="candidate",
        head=None,
        source_name="drive",
        hold_ids=(),
        pass_id="p",
        actor="worker:test",
        decided=decided,
    )
    assert {k: row[k] for k in decided.columns()} == {
        "mechanism": "listing",
        "listing_count": 2,
        "listing_digest": digest,
        "profile_digest": "ab" * 32,
    }
    read = store.removal({**row, "address_sha256": "a" * 64})
    columns = (read.mechanism, read.listing_count, read.listing_digest, read.profile_digest)
    assert columns == ("listing", 2, digest, "ab" * 32)
    # A rewrite carries them, and the state it moves to.
    assert store.rewritten(row, state="removed")["listing_digest"] == digest


@pytest.mark.parametrize(
    ("cause", "mechanism"), [("store_retired", "lookup"), ("channel_change", "scope_change")]
)
def test_a_record_written_before_mechanisms_takes_its_causes_on_a_rewrite(
    cause: str, mechanism: str
) -> None:
    row = _row("doc://a", "deferred", cause=cause, mechanism="")
    assert store.rewritten(row, state="removed")["mechanism"] == mechanism
    # A named one is kept, and a rewrite that names one wins.
    assert store.rewritten({**row, "mechanism": "feed"}, state="removed")["mechanism"] == "feed"
    assert store.rewritten(row, mechanism="rule")["mechanism"] == "rule"


async def test_the_retirement_reads_count_a_sources_decided_records_in_its_window() -> None:
    at = datetime(2026, 12, 1, tzinfo=UTC)
    ch = (
        RecordingCH()
        .on(
            "GROUP BY mechanism, cause",
            [{"mechanism": "listing", "cause": "store_retired", "n": 3, "last_at": at}],
        )
        .on("mechanism = 'listing'", [])
    )
    (count,) = await store.retirement_summary(ORG, NS, source_name="drive", days=30, ch=ch)
    assert count == store.RetirementTally("listing", "store_retired", 3, at)
    assert await store.last_listing(ORG, NS, source_name="drive", days=30, ch=ch) is None
    for call in ch.calls:
        assert "FROM loom.document_removals FINAL" in call.sql
        assert "source_name = {name:String}" in call.sql
        # Both bounds: created in the window, and changed in it, which the minmax index
        # of `changed_at` skips granules by under FINAL without the exact mode.
        for column in ("created_at", "changed_at"):
            assert f"{column} >= now64(3) - toIntervalDay({{days:UInt16}})" in call.sql
        assert call.sql.endswith(
            "SETTINGS use_skip_indexes_if_final_exact_mode = 0,"
            " ignore_data_skipping_indices = 'state_set'"
        )
        assert {k: call.params[k] for k in ("org", "ns", "name", "days")} == {
            "org": ORG,
            "ns": NS,
            "name": "drive",
            "days": 30,
        }
    summary, last = ch.calls
    assert "state IN ('removed', 'purged', 'deferred')" in summary.sql
    assert summary.params["lim"] == store.RETIREMENT_ROWS
    assert (
        "GROUP BY pass_id, listing_count, listing_digest, profile_digest ORDER BY at DESC LIMIT 1"
    ) in last.sql
    assert "AND listing_digest != ''" in last.sql  # a repository's deferral records none


@needs_clickhouse
async def test_the_retirement_reads_answer_the_newest_versions_inside_the_window(
    kept: KeptCH,
) -> None:
    """Fails when a retirement read counts a record created before the window, or one
    whose newest version is `cancelled`, or answers a listing that recorded no digest
    (a repository's deferral) as the newest listing decision."""
    listed = Decided("listing", 2, listing_digest(["file-1", "file-2"]), "ab" * 32).columns()
    retiring = {"kind": "restorable", "cause": "store_retired", "source_name": "drive"}
    await _versions(
        kept,
        _row("doc://a", "removed", days_ago=2, pass_id="p_list", **retiring, **listed),
        _row("doc://b", "candidate", days_ago=2, pass_id="p_list", **retiring, **listed),
        _row("doc://b", "cancelled", days_ago=2, pass_id="p_list", **retiring, **listed),
        _row("doc://c", "removed", days_ago=40, pass_id="p_old", **retiring, **listed),
        _row("doc://d", "deferred", days_ago=1, pass_id="p_repo", **retiring, mechanism="listing"),
    )
    counts = await store.retirement_summary(ORG, NS, source_name="drive", days=30, ch=kept)
    assert [(c.mechanism, c.cause, c.count) for c in counts] == [("listing", "store_retired", 2)]
    last = await store.last_listing(ORG, NS, source_name="drive", days=30, ch=kept)
    assert last is not None
    assert (last.pass_id, last.listing_count, last.retired) == ("p_list", 2, 1)
    assert (last.listing_digest, last.profile_digest) == (
        listed["listing_digest"],
        listed["profile_digest"],
    )


@needs_clickhouse
async def test_the_newest_listing_decision_is_one_listing_whole(kept: KeptCH) -> None:
    """Fails when a pass that recorded two listings is answered with one listing's count
    beside another's digest, a pair that matches no listing read."""
    first = Decided("listing", 2, listing_digest(["file-1", "file-2"])).columns()
    second = Decided("listing", 3, listing_digest(["file-1", "file-2", "file-3"])).columns()
    retiring = {"kind": "restorable", "cause": "store_retired", "source_name": "drive"}
    await _versions(
        kept,
        _row("doc://a", "removed", days_ago=0.5, pass_id="p_two", **retiring, **first),
        _row("doc://b", "removed", days_ago=0.1, pass_id="p_two", **retiring, **second),
    )
    last = await store.last_listing(ORG, NS, source_name="drive", days=30, ch=kept)
    assert last is not None
    assert (last.pass_id, last.listing_count, last.listing_digest, last.retired) == (
        "p_two",
        3,
        second["listing_digest"],
        1,
    )


def _within_a_field(ch: RecordingCH) -> None:
    from clickhouse_connect.driver.binding import format_bind_value

    for s in ch.calls:
        for name, value in s.params.items():
            assert len(format_bind_value(value).encode()) <= ch_params.FIELD_BYTES, name


async def test_a_thousand_keys_are_cut_to_the_field() -> None:
    ch = RecordingCH(strict=False)
    keys = [(address_sha256(f"doc://{i}"), removal_id_for("p", f"doc://{i}")) for i in range(1000)]
    cut = datetime(2026, 8, 1, tzinfo=UTC)
    assert await store.delete_finished(ORG, NS, keys, cut=cut, ch=ch) == 1000
    assert len(ch.calls) == 2
    for s in ch.calls:
        assert s.params["cut"] == cut
        assert s.sql.endswith("SETTINGS lightweight_deletes_sync = 0")
        assert "state" not in s.sql
    _within_a_field(ch)


async def test_a_thousand_addresses_are_read_a_slice_at_a_time() -> None:
    ch = RecordingCH(strict=False)
    hashes = [address_sha256(f"doc://{i}") for i in range(1000)]
    await store.removed_records(ORG, NS, hashes, ch=ch)
    assert len(ch.calls) > 1
    _within_a_field(ch)
    ch = RecordingCH(strict=False)
    keys = [(h, removal_id_for("p", h)) for h in hashes]
    records = [
        store.removal(
            {
                **_row("x", "removed"),
                "address_sha256": h,
                "removal_id": r,
                "item_time": None,
                "changed_at": None,
            }
        )
        for h, r in keys
    ]
    await store.rewrite(ORG, NS, records, state="purged", hold_ids=None, pass_id="p", ch=ch)
    assert len(ch.calls) > 1
    _within_a_field(ch)
