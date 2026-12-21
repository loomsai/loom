"""`loom erasure-re-verify --completed-since` against ClickHouse: a saga a previous
build completed without erasing a table this build added (rolling-upgrades rule 14)
leaves orphan row links, and a read receipt can land after any saga's census. Only
those are deleted. Data written after the erasure finished is not touched.

`--purge`: a saga an older build completed by stamping its scope's rows leaves them in
the tables; those stamped at or before its census are deleted, and what was written since
stays."""

from __future__ import annotations

import argparse
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.integration._resources import unique_org

NS = "re-verify"


@pytest.fixture
async def ch() -> Any:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


_EDGE_KEYS = ("org", "namespace", "memory_id", "user_id", "content_sha256")


def _triple_row(org: str, memory_id: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "memory_id": memory_id,
        "user_id": "u1",
        "content_sha256": "0" * 64,
        "subject": "user",
        "relation": "live_in",
        "object": "rome",
        "inferred": False,
    }


async def _edge_rows(ch: Any, org: str) -> int:
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.entity_edge_rows WHERE org = {org:String}",
        params={"org": org},
    )
    return int(row["n"])


async def _triple_rows(ch: Any, org: str) -> set[str]:
    rows = await ch.query_all(
        "SELECT toString(memory_id) AS id FROM loom.entity_triple_rows WHERE org = {org:String}",
        params={"org": org},
    )
    return {str(r["id"]) for r in rows}


async def _live_memory(ch: Any, org: str, key: str) -> int:
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.memory FINAL WHERE org = {org:String} "
        "AND memory_key = {k:String} AND tombstoned_at IS NULL",
        params={"org": org, "k": key},
    )
    return int(row["n"])


def _memory_row(org: str, key: str, memory_id: str, **over: Any) -> dict[str, Any]:
    row = {
        "org": org,
        "namespace": NS,
        "agent": "a",
        "user_id": "u1",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": "user lives in rome",
        "version": 1,
        "memory_id": memory_id,
    }
    return {**row, **over}


async def _completed_saga(
    org: str,
    requested_at: datetime,
    verified_at: datetime,
    *,
    user_id: str = "",
    stamped: bool = False,
) -> str:
    """A saga of the namespace, or with `user_id` of that user, completed with every step
    checkpointed and a clean census that finished at `verified_at`; with `stamped`, as an
    older build that stamped its rows recorded it."""
    from server.erasure.api.erasure import ErasureRequestInput
    from server.erasure.app.saga import checkpoint, request_row_template
    from server.erasure.app.saga_steps import NAMESPACE_STEPS, USER_STEPS

    if user_id:
        request = ErasureRequestInput(
            org=org, scope_type="user_id", scope_value=user_id, requester="itest"
        )
    else:
        request = ErasureRequestInput(
            org=org,
            scope_type="namespace_list",
            scope_value=json.dumps({"namespaces": [NS], "purge": False, "external": False}),
            requester="itest",
            external=False,
        )
    erasure_id = str(uuid.uuid4())
    done = [name for name, _ in (USER_STEPS if user_id else NAMESPACE_STEPS)] + ["verify.residue"]
    row = request_row_template(
        erasure_id=erasure_id,
        input=request,
        actor="itest",
        requested_at=requested_at,
        attempts=1,
        reference="",
        detail="",
    )
    row["purge"] = not stamped
    await checkpoint(
        row=row,
        status="completed",
        steps_completed=done,
        current_step=len(done),
        completed_at=verified_at,
        extra={"residue_count": 0, "residue": "{}", "verified_at": verified_at},
    )
    return erasure_id


def _recorded_and_verified() -> tuple[datetime, datetime]:
    """An erasure recorded an hour ago whose census finished a minute later, in whole
    seconds as the ledger and a receipt hold them. Both are in the past: a run that lost
    a bound would read up to the present second and delete the receipts that must stay."""
    recorded = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(hours=1)
    return recorded, recorded + timedelta(minutes=1)


def _receipt(org: str, key: str, ts: datetime, **over: Any) -> dict[str, Any]:
    """A receipt of a read of `key`, stamped `ts`: by a service account for no end user,
    unless `over` names the reader."""
    row = {
        "ts": ts,
        "org": org,
        "namespace": NS,
        "kind": "memory",
        "item_key": key,
        "operation": "memory.get",
        "actor": "svc",
        "user_id": "-",
    }
    return {**row, **over}


async def _receipt_keys(ch: Any, org: str) -> set[str]:
    rows = await ch.query_all(
        "SELECT item_key FROM loom.read_receipts WHERE org = {org:String}",
        params={"org": org},
    )
    return {str(r["item_key"]) for r in rows}


async def _memory_keys(ch: Any, org: str) -> set[str]:
    """Every row's key, a stamped one too: what a delete took is gone."""
    rows = await ch.query_all(
        "SELECT memory_key FROM loom.memory WHERE org = {org:String}", params={"org": org}
    )
    return {str(r["memory_key"]) for r in rows}


def _shared_row(org: str, key: str, source: str, tombstoned_at: datetime) -> dict[str, Any]:
    """A shared copy promoted from `source` (`org/namespace/agent/user/session/key`)."""
    return {
        "org": org,
        "namespace": NS,
        "memory_key": key,
        "value": "the team lives in rome",
        "memory_type": "semantic",
        "confidence": 1.0,
        "promoted_from": [source],
        "promotion_event": str(uuid.uuid4()),
        "promoted_by": "explicit",
        "reversible_until": tombstoned_at,
        "tombstoned_at": tombstoned_at,
        "version": 1,
    }


async def _shared_keys(ch: Any, org: str) -> set[str]:
    rows = await ch.query_all(
        "SELECT memory_key FROM loom.shared WHERE org = {org:String}", params={"org": org}
    )
    return {str(r["memory_key"]) for r in rows}


def _args(org: str, erasure_id: str, since: datetime) -> argparse.Namespace:
    return argparse.Namespace(
        org=org,
        id=[erasure_id],
        resume=False,
        skip_external=False,
        orphan_graph=False,
        erase=False,
        batch=200,
        show=20,
        requester="itest",
        purge=False,
        completed_since=since,
    )


async def test_only_orphan_row_links_go_and_later_writes_stay(ch: Any) -> None:
    from server.cli import hygiene

    org = unique_org("re-verify")
    now = datetime.now(UTC).replace(tzinfo=None)
    erasure_id = await _completed_saga(org, now, now)
    # The link an older build's saga did not know to delete: its memory is gone.
    orphan_id = str(uuid.uuid4())
    # A memory written after the erasure finished, with its own link.
    later_id = str(uuid.uuid4())
    await ch.insert("loom.entity_triple_rows", [_triple_row(org, orphan_id)])
    edge = {k: v for k, v in _triple_row(org, orphan_id).items() if k in _EDGE_KEYS}
    await ch.insert("loom.entity_edge_rows", [{**edge, "entity_a": "rome", "entity_b": "user"}])
    await ch.insert("loom.memory", [_memory_row(org, "later", later_id)])
    await ch.insert("loom.entity_triple_rows", [_triple_row(org, later_id)])
    assert await _triple_rows(ch, org) == {orphan_id, later_id}
    assert await _edge_rows(ch, org) == 1

    args = _args(org, erasure_id, now - timedelta(minutes=1))
    # Read-only: the orphan is found, and nothing is erased.
    assert await hygiene._re_verify_run(ch, args) == 1
    assert await _triple_rows(ch, org) == {orphan_id, later_id}

    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    # Only the orphan went; the later memory and its link stay.
    assert await _triple_rows(ch, org) == {later_id}
    assert await _edge_rows(ch, org) == 0
    assert await _live_memory(ch, org, "later") == 1

    # Nothing orphan is left, so a second read-only run is clean.
    args.resume = False
    assert await hygiene._re_verify_run(ch, args) == 0

    # A saga verified before the cut is not taken.
    args.completed_since = now + timedelta(minutes=1)
    assert await hygiene._re_verify_run(ch, args) == 0


def _ref_row(org: str, memory_id: str) -> dict[str, Any]:
    return {
        "org": org,
        "namespace": NS,
        "memory_id": memory_id,
        "code_namespace": "code-widgets",
        "ref": "12",
        "agent": "a",
        "user_id": "u1",
        "memory_key": "k",
        "cue": "waiting",
        "cue_version": 1,
        "inputs_hash": "h",
        "written_at": datetime(2026, 12, 1),
        "version": 1,
    }


async def test_event_refs_left_by_an_older_saga(ch: Any) -> None:
    """A saga of a build without loom.memory_event_refs left its refs (rolling-upgrades
    rule 208): they go, and the refs of a memory written since stay."""
    from server.cli import hygiene

    org = unique_org("re-verify")
    now = datetime.now(UTC).replace(tzinfo=None)
    erasure_id = await _completed_saga(org, now, now)
    orphan_id, later_id = str(uuid.uuid4()), str(uuid.uuid4())
    await ch.insert("loom.memory", [_memory_row(org, "later", later_id)])
    await ch.insert("loom.memory_event_refs", [_ref_row(org, orphan_id), _ref_row(org, later_id)])
    refs = "SELECT toString(memory_id) AS id FROM loom.memory_event_refs WHERE org = {org:String}"

    args = _args(org, erasure_id, now - timedelta(minutes=1))
    assert await hygiene._re_verify_run(ch, args) == 1
    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert {str(r["id"]) for r in await ch.query_all(refs, params={"org": org})} == {later_id}


async def test_a_later_memory_soft_deleted_keeps_its_link(ch: Any) -> None:
    # memory.delete tombstones a row that can still be restored. One written after
    # the erasure finished is not the saga's, so its link is not an orphan. A memory
    # the saga itself tombstoned has no row since the census, so its link goes.
    from server.cli import hygiene

    org = unique_org("re-verify")
    now = datetime.now(UTC).replace(tzinfo=None)
    erasure_id = await _completed_saga(org, now, now)
    erased_id = str(uuid.uuid4())
    before = now - timedelta(hours=1)
    await ch.insert(
        "loom.memory",
        [_memory_row(org, "erased", erased_id, updated_at=before, tombstoned_at=now)],
    )
    later_id = str(uuid.uuid4())
    await ch.insert("loom.memory", [_memory_row(org, "later", later_id)])
    await ch.insert(
        "loom.memory",
        [_memory_row(org, "later", later_id, version=2, status="tombstoned", tombstoned_at=now)],
    )
    await ch.insert(
        "loom.entity_triple_rows", [_triple_row(org, erased_id), _triple_row(org, later_id)]
    )
    assert await _live_memory(ch, org, "later") == 0

    args = _args(org, erasure_id, now - timedelta(minutes=1))
    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert await _triple_rows(ch, org) == {later_id}


async def test_a_namespaces_late_receipts_go_and_later_ones_stay(
    ch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A namespace's receipts stamped before the second its erasure's census finished in
    are the erasure's; from that second on the namespace may hold other items."""
    from server.cli import hygiene

    org = unique_org("re-verify")
    recorded, verified = _recorded_and_verified()
    erasure_id = await _completed_saga(org, recorded, verified)
    await ch.insert(
        "loom.read_receipts",
        [
            # Read before the erasure and while it ran: both landed after its census.
            _receipt(org, "before", recorded - timedelta(seconds=10)),
            _receipt(org, "while-it-ran", recorded + timedelta(seconds=30)),
            # The census's own second counts as later.
            _receipt(org, "census-second", verified),
            _receipt(org, "after", verified + timedelta(seconds=10)),
            # Another namespace is not the erasure's.
            _receipt(org, "elsewhere", recorded - timedelta(seconds=10), namespace="other"),
        ],
    )
    kept = {"census-second", "after", "elsewhere"}
    args = _args(org, erasure_id, recorded)
    # Read-only: the two are counted, and nothing is deleted.
    assert await hygiene._re_verify_run(ch, args) == 1
    assert "    late read_receipts: 2\n" in capsys.readouterr().out
    assert await _receipt_keys(ch, org) == kept | {"before", "while-it-ran"}

    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert "    late read_receipts: deleted 2; left 0\n" in capsys.readouterr().out
    assert await _receipt_keys(ch, org) == kept

    # Nothing late is left, so a second read-only run is clean.
    args.resume = False
    assert await hygiene._re_verify_run(ch, args) == 0
    assert "    late read_receipts: 0\n" in capsys.readouterr().out


async def test_a_users_late_receipts_go_and_later_reads_stay(
    ch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A user's receipts stamped up to the second the erasure was recorded in are the
    erasure's, as its census counts them; the user's reads after it are later activity."""
    from server.cli import hygiene

    org = unique_org("re-verify")
    reader = f"reader-{uuid.uuid4().hex[:12]}"
    recorded, verified = _recorded_and_verified()
    erasure_id = await _completed_saga(org, recorded, verified, user_id=reader)
    await ch.insert(
        "loom.read_receipts",
        [
            # The user's reads up to the recorded second, as the end user and as the token.
            _receipt(org, "as-user", recorded - timedelta(seconds=10), user_id=reader),
            _receipt(org, "as-actor", recorded, actor=reader),
            # Reads the user made after asking, the census not yet finished.
            _receipt(org, "next-second", recorded + timedelta(seconds=1), user_id=reader),
            _receipt(org, "while-it-ran", recorded + timedelta(seconds=30), user_id=reader),
            # Another reader's receipt is not the erasure's.
            _receipt(org, "another-reader", recorded - timedelta(seconds=10), user_id="other"),
        ],
    )
    kept = {"next-second", "while-it-ran", "another-reader"}
    args = _args(org, erasure_id, recorded)
    assert await hygiene._re_verify_run(ch, args) == 1
    assert "    late read_receipts: 2\n" in capsys.readouterr().out
    assert await _receipt_keys(ch, org) == kept | {"as-user", "as-actor"}

    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert "    late read_receipts: deleted 2; left 0\n" in capsys.readouterr().out
    assert await _receipt_keys(ch, org) == kept

    args.resume = False
    assert await hygiene._re_verify_run(ch, args) == 0


def _lineage_edge(org: str, namespace: str, key: str, version: int, **over: Any) -> dict[str, Any]:
    """A lineage edge of an extractor decision in `namespace` quoting NS's document."""
    row = {
        "org": org,
        "namespace": namespace,
        "agent": "loom-decisions",
        "memory_key": key,
        "doc_namespace": NS,
        "source_uri": "notes/handover.md",
        "memory_id": str(uuid.uuid4()),
        "section": "Handover",
        "origin": "document",
        "item_type": "other_document",
        "quotes": '[{"text": "The rota moves on Mondays."}]',
        "state": "live",
        "version": version,
    }
    return {**row, **over}


async def _lineage_heads(ch: Any, org: str) -> dict[str, tuple[str, str, str, str]]:
    """key -> (namespace, cause, quotes, doc_user_id) of each edge head."""
    rows = await ch.query_all(
        "SELECT memory_key, namespace, cause, quotes, doc_user_id"
        " FROM loom.decision_sources FINAL WHERE org = {org:String}",
        params={"org": org},
    )
    return {
        str(r["memory_key"]): (
            str(r["namespace"]),
            str(r["cause"]),
            str(r["quotes"]),
            str(r["doc_user_id"]),
        )
        for r in rows
    }


async def test_lineage_edges_a_namespace_saga_left_go_or_are_stamped(
    ch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A saga of a build without the lineage steps left the namespace's edges and another
    namespace's edge quoting its document: the first go, the second is stamped `erasure`
    without its quote, and an edge written after the census stays as written."""
    from server.cli import hygiene
    from server.erasure.store.steps_lineage import version_at

    org = unique_org("re-verify")
    recorded, verified = _recorded_and_verified()
    erasure_id = await _completed_saga(org, recorded, verified)
    before, after = (
        version_at(verified - timedelta(seconds=30)),
        version_at(verified + timedelta(seconds=30)),
    )
    quote = '[{"text": "The rota moves on Mondays."}]'
    await ch.insert(
        "loom.decision_sources",
        [
            _lineage_edge(org, NS, "here", before),
            _lineage_edge(org, "trunk", "quoting", before),
            _lineage_edge(org, "trunk", "later", after),
        ],
    )
    args = _args(org, erasure_id, recorded)
    assert await hygiene._re_verify_run(ch, args) == 1
    assert "    decision lineage edges before the census: 2\n" in capsys.readouterr().out

    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert "before the census: deleted 2; left 0\n" in capsys.readouterr().out
    assert await _lineage_heads(ch, org) == {
        "quoting": ("trunk", "erasure", "[]", ""),
        "later": ("trunk", "", quote, ""),
    }

    args.resume = False
    assert await hygiene._re_verify_run(ch, args) == 0


async def test_lineage_edges_quoting_a_users_documents_are_stamped(
    ch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """A user saga of a build without the lineage step deleted the user's documents and
    left the edges quoting them: found by the uploader they record, they are stamped
    `erasure` without the quote or the user's id; another uploader's edge stays."""
    from server.cli import hygiene
    from server.erasure.store.steps_lineage import version_at

    org = unique_org("re-verify")
    user = f"u-{uuid.uuid4().hex[:12]}"
    recorded, verified = _recorded_and_verified()
    erasure_id = await _completed_saga(org, recorded, verified, user_id=user)
    before = version_at(verified - timedelta(seconds=30))
    quote = '[{"text": "The rota moves on Mondays."}]'
    await ch.insert(
        "loom.decision_sources",
        [
            _lineage_edge(org, "trunk", "theirs", before, doc_user_id=user),
            _lineage_edge(org, "trunk", "another", before, doc_user_id="someone-else"),
        ],
    )
    args = _args(org, erasure_id, recorded)
    assert await hygiene._re_verify_run(ch, args) == 1
    assert "    decision lineage edges before the census: 1\n" in capsys.readouterr().out

    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert await _lineage_heads(ch, org) == {
        "theirs": ("trunk", "erasure", "[]", ""),
        "another": ("trunk", "", quote, "someone-else"),
    }


def _purge_args(org: str, erasure_id: str) -> argparse.Namespace:
    args = _args(org, erasure_id, datetime(1970, 1, 1))
    args.purge, args.completed_since = True, None
    return args


async def test_purge_deletes_what_an_older_namespace_saga_stamped(
    ch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """The rows the saga stamped at or before its census go; a row written since, live or
    stamped by its own writer later, stays."""
    from server.cli import hygiene

    org = unique_org("re-verify")
    recorded, verified = _recorded_and_verified()
    erasure_id = await _completed_saga(org, recorded, verified, stamped=True)
    stamp = verified - timedelta(seconds=30)
    await ch.insert(
        "loom.memory",
        [
            _memory_row(org, "erased", str(uuid.uuid4()), tombstoned_at=stamp),
            _memory_row(org, "later", str(uuid.uuid4()), tombstoned_at=None),
            _memory_row(
                org,
                "deleted-later",
                str(uuid.uuid4()),
                tombstoned_at=verified + timedelta(seconds=30),
            ),
            _memory_row(
                org, "elsewhere", str(uuid.uuid4()), namespace="other", tombstoned_at=stamp
            ),
        ],
    )
    # the alias map the census leaves out holds a name taken from the erased memory
    await ch.insert(
        "loom.entity_canonical_map",
        [
            {
                "org": org,
                "namespace": NS,
                "mention_text": "alice s.",
                "canonical_text": "Alice Smith",
                "tombstoned_at": stamp,
            }
        ],
    )
    kept = {"later", "deleted-later", "elsewhere"}
    args = _purge_args(org, erasure_id)
    # Read-only: the stamped rows are counted, and nothing is deleted.
    assert await hygiene._re_verify_run(ch, args) == 1
    counted = f'completed: 2 stamped by {verified} {{"entity_canonical_map": 1, "memory": 1}}'
    assert counted in capsys.readouterr().out
    assert await _memory_keys(ch, org) == kept | {"erased"}

    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert "    deleted 2; left 0\n" in capsys.readouterr().out
    assert await _memory_keys(ch, org) == kept
    assert await _live_memory(ch, org, "later") == 1
    # a narrow table takes the mutation: the row is gone from the parts, not only masked
    row = await ch.query_one(
        "SELECT count() AS n FROM loom.entity_canonical_map WHERE org = {org:String} "
        "SETTINGS apply_deleted_mask = 0",
        params={"org": org},
    )
    assert int(row["n"]) == 0

    args.resume = False
    assert await hygiene._re_verify_run(ch, args) == 0


async def test_purge_deletes_what_an_older_user_saga_stamped(
    ch: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    from server.cli import hygiene

    org = unique_org("re-verify")
    user = f"user-{uuid.uuid4().hex[:12]}"
    recorded, verified = _recorded_and_verified()
    erasure_id = await _completed_saga(org, recorded, verified, user_id=user, stamped=True)
    stamp = verified - timedelta(seconds=30)
    await ch.insert(
        "loom.memory",
        [
            _memory_row(org, "erased", str(uuid.uuid4()), user_id=user, tombstoned_at=stamp),
            # the user writes again after the erasure
            _memory_row(org, "later", str(uuid.uuid4()), user_id=user, tombstoned_at=None),
            # another user's row, stamped by a delete of their own
            _memory_row(org, "another-user", str(uuid.uuid4()), tombstoned_at=stamp),
        ],
    )
    # a shared copy promoted from the erased row, which the user saga stamped too, and one
    # of another user's
    await ch.insert(
        "loom.shared",
        [
            _shared_row(org, "team-erased", f"{org}/{NS}/a/{user}/-/erased", stamp),
            _shared_row(org, "team-other", f"{org}/{NS}/a/u1/-/another-user", stamp),
        ],
    )
    kept = {"later", "another-user"}
    args = _purge_args(org, erasure_id)
    assert await hygiene._re_verify_run(ch, args) == 1
    counted = f'completed: 2 stamped by {verified} {{"memory": 1, "shared": 1}}'
    assert counted in capsys.readouterr().out

    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert "    deleted 2; left 0\n" in capsys.readouterr().out
    assert await _memory_keys(ch, org) == kept
    assert await _shared_keys(ch, org) == {"team-other"}


async def test_purge_leaves_a_saga_this_build_ran_alone(ch: Any) -> None:
    from server.cli import hygiene

    org = unique_org("re-verify")
    recorded, verified = _recorded_and_verified()
    erasure_id = await _completed_saga(org, recorded, verified)
    stamp = verified - timedelta(seconds=30)
    # a row its writer deleted before the erasure, which this build's saga would have
    # deleted: not the --purge pass's to judge
    await ch.insert(
        "loom.memory", [_memory_row(org, "soft", str(uuid.uuid4()), tombstoned_at=stamp)]
    )
    args = _purge_args(org, erasure_id)
    args.resume = True
    assert await hygiene._re_verify_run(ch, args) == 0
    assert await _memory_keys(ch, org) == {"soft"}
