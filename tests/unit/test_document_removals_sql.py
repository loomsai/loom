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
from server.knowledge.domain.removals import NIL_DOC_ID, deferral_id, removal_id_for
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
    )
    a, b, d = (address_sha256(u) for u in ("doc://a", "doc://b", "doc://d"))
    latest = await store.latest(ORG, NS, [a, b, d], ch=kept)
    assert latest[a].removal_id == "newer" and latest[b].hold_ids == (7, 9)
    assert latest[b].doc_id == "" and d not in latest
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
    )
    assert set(row) == set(store._STORED) == schema - {"version"}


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
