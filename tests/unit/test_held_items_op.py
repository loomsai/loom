"""`knowledge.source.held`: the list shows the held values of the documents' live revisions,
a release stores its decision and puts the value back at each placeholder, a purge stores
its decision with no sealed value, masks, purges the versions below its rewrite and
deletes the versions of the value's row older than its decision. An
unconfirmed call describes the item and writes nothing; only a confirmed release or purge
writes an audit row, once its decision is stored, also when what follows it fails. A purge of a document a legal hold covers is refused, and no decision
is stored while a replica runs a build whose purge would delete it."""

from __future__ import annotations

import base64
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch
from server.core.cursor_envelope import pack
from server.core.errors import (
    BackendUnavailableError,
    CursorFiltersChangedError,
    CursorInvalidError,
    LegalHoldError,
    NotFoundError,
    OverloadedError,
    ValidationError,
)
from server.knowledge.api.models_held import HELD_LIST_MAX, KnowledgeSourceHeldInput
from server.knowledge.api.ops_held import knowledge_source_held
from server.knowledge.app import held_items as app
from server.knowledge.app import screening, writes
from server.knowledge.domain import screen
from server.knowledge.domain.source_controls import HELD_DECISIONS_MIGRATION
from server.knowledge.store import document_purge
from server.knowledge.store import held_items as store
from server.knowledge.store.pg_documents import HeadMoved
from server.operations.base import Role
from tests.unit.held_items_world import PLACEHOLDER, URI, VALUE, World, head, row, source

# The gate itself, before the fixture opens it.
REQUIRE_OPEN = screening.require_open


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return World().install(monkeypatch)


def call(**over: Any) -> Any:
    body = {"org": "acme", "namespace": "docs", "name": "wiki", **over}
    return app.handle_knowledge_source_held(KnowledgeSourceHeldInput(**body))


def test_the_op_is_a_namespace_admins_and_writes_its_own_audit_rows() -> None:
    assert knowledge_source_held.required_role == Role.ADMIN
    assert (knowledge_source_held.audit, knowledge_source_held.idempotent) == (False, False)


async def test_a_list_shows_only_the_items_of_each_documents_live_revision(world: World) -> None:
    old = row(2, uri="kb://acme/old.md", revision=1)
    world.pages = [[row(1), old]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}, old["source_uri"]: {"revision": 2}}
    out = await call()
    assert [(i.item_id, i.title, i.revision) for i in out.items] == [
        (row(1)["item_id"], "Runbook", 2)
    ]
    assert out.next_cursor == ""
    assert world.events("audit") == []


async def test_a_list_pages_after_its_last_item_and_refuses_another_sources_cursor(
    world: World,
) -> None:
    page = [row(n, uri=f"kb://acme/{n:03}.md") for n in range(1, HELD_LIST_MAX + 2)]
    world.pages = [page]
    world.labels = {r["source_uri"]: {"revision": 2, "title": ""} for r in page}
    out = await call()
    assert len(out.items) == HELD_LIST_MAX and out.next_cursor
    world.pages = [page[HELD_LIST_MAX:]]
    second = await call(cursor=out.next_cursor)
    last = page[HELD_LIST_MAX - 1]
    assert world.events("listed")[-1][1] == (last["source_uri"], last["match_hmac"])
    assert [i.item_id for i in second.items] == [page[-1]["item_id"]]
    world.src = source(name="other")
    with pytest.raises(CursorFiltersChangedError):
        await call(name="other", cursor=out.next_cursor)


def _stale_page(first: int) -> list[dict[str, Any]]:
    """A full page of rows of revisions older than their heads (`_labels`)."""
    return [
        row(n, uri=f"kb://acme/{n:04}.md", revision=1)
        for n in range(first, first + HELD_LIST_MAX + 1)
    ]


def _labels(rows: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {r["source_uri"]: {"revision": 2} for r in rows}


async def test_a_list_reads_past_a_page_of_rows_it_leaves_out(world: World) -> None:
    stale = _stale_page(1)
    world.pages = [stale, [row(9000)]]
    world.labels = _labels([*stale, row(9000)])
    out = await call()
    assert [i.item_id for i in out.items] == [row(9000)["item_id"]]
    assert out.next_cursor == ""


async def test_a_list_stops_after_its_pages_with_a_cursor_that_names_no_address(
    world: World,
) -> None:
    """Every row of five pages is left out: the answer lists none, and its cursor reads on
    after the last row read without naming that row's address."""
    pages = [_stale_page(1 + i * (HELD_LIST_MAX + 1)) for i in range(5)]
    world.pages = [*pages, [row(9000)]]
    world.labels = _labels([r for page in pages for r in page] + [row(9000)])
    out = await call()
    assert out.items == [] and out.next_cursor and len(world.events("listed")) == 5
    cursor = out.next_cursor
    assert b"kb://" not in base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
    second = await call(cursor=out.next_cursor)
    last = pages[-1][-1]
    assert world.events("listed")[-1][1] == (last["source_uri"], last["match_hmac"])
    assert [i.item_id for i in second.items] == [row(9000)["item_id"]]


async def test_a_list_pages_past_an_item_of_a_long_address(world: World) -> None:
    long_uri = "kb://acme/" + "a" * 2038
    page = [row(n, uri=f"kb://acme/{n:03}.md") for n in range(1, HELD_LIST_MAX + 2)]
    page[HELD_LIST_MAX - 1] = row(HELD_LIST_MAX, uri=long_uri)
    world.pages = [page, []]
    world.labels = {r["source_uri"]: {"revision": 2, "title": ""} for r in page}
    out = await call()
    assert len(long_uri) == 2048 and out.items[-1].source_uri == long_uri
    await call(cursor=out.next_cursor)
    assert world.events("listed")[-1][1] == (long_uri, page[HELD_LIST_MAX - 1]["match_hmac"])


async def test_a_cursor_whose_position_was_not_sealed_here_is_refused(world: World) -> None:
    forged = pack({"at": "not-sealed"}, app._digest(world.src))
    with pytest.raises(CursorInvalidError):
        await call(cursor=forged)
    assert world.events("listed") == []


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_an_unconfirmed_call_describes_the_item_and_writes_nothing(
    world: World, action: str
) -> None:
    world.rows = {row(1)["item_id"]: row(1)}
    world.labels = {URI: {"revision": 2, "title": "Runbook"}}
    with pytest.raises(ValidationError) as caught:
        await call(action=action, item_id=row(1)["item_id"])
    detail = caught.value.to_detail()
    assert detail["code"] == "CONFIRM_REQUIRED"
    assert {k: detail[k] for k in ("source", "document", "source_uri", "kind", "action")} == {
        "source": "wiki",
        "document": "Runbook",
        "source_uri": URI,
        "kind": "github_token",
        "action": action,
    }
    assert detail["held_at"].startswith("2026-11-02T10:00")
    assert VALUE not in str(detail)
    assert ("purge" in action) == ("deleted for good" in detail["message"])
    assert world.events("insert") == world.events("audit") == world.events("upsert") == []


@pytest.mark.parametrize("confirm", ["", "f" * 24])
async def test_an_unknown_item_is_not_found_with_or_without_confirm(
    world: World, confirm: str
) -> None:
    with pytest.raises(NotFoundError):
        await call(action="release", item_id="f" * 24, confirm=confirm)
    assert world.events("insert") == []


async def test_a_copy_a_read_withholds_is_not_listed_and_answers_as_missing(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def served(org: str, ns: str, uris: list[str], **_: Any) -> list[str]:
        return [u for u in uris if u != URI]

    async def hidden(org: str, ns: str, uri: str, **_: Any) -> bool:
        return uri == URI

    monkeypatch.setattr(app.copy_freshness, "served", served)
    monkeypatch.setattr(app.copy_freshness, "hidden", hidden)
    world.pages = [[row(1)]]
    world.labels = {URI: {"revision": 2, "title": "Runbook"}}
    assert (await call()).items == []
    assert world.events("labels") == []
    world.rows = {row(1)["item_id"]: row(1)}
    with pytest.raises(NotFoundError):
        await call(action="purge", item_id=row(1)["item_id"], confirm=row(1)["item_id"])
    assert world.events("insert") == world.events("audit") == []


async def test_a_release_or_purge_needs_an_item_id(world: World) -> None:
    with pytest.raises(ValidationError) as caught:
        await call(action="purge")
    assert caught.value.to_detail()["reason"] == "item_id_missing"


async def test_a_release_stores_the_decision_then_restores_every_placeholder(world: World) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here, and {PLACEHOLDER} there")}
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    kinds = [k for k, _ in world.log if k in ("insert", "upsert", "audit")]
    assert kinds == ["insert", "upsert", "audit"]
    (decision,) = world.events("insert")[0]
    # Who decided is the audit row's actor, never stored on the held row.
    assert (decision["state"], decision["decided_by"], decision["sealed_span"]) == (
        "released",
        "",
        "sealed",
    )
    assert "version" not in decision and world.events("holds") == []
    body, kwargs = world.events("upsert")[0]
    assert body.content == f"use {VALUE} here, and {VALUE} there"
    assert (kwargs["review_route"], kwargs["read_version"], kwargs["rewrite"]) == (
        "internal:held-release",
        50,
        True,
    )
    assert kwargs["stamp"]["actor"] == "process:held-values"
    assert (out.state, out.rewritten, out.revision) == ("released", True, 3)
    event, audited = world.events("audit")[0]
    assert event == "knowledge.source.held"
    assert audited["subject"] == {
        "source": "wiki",
        "action": "release",
        "item_id": held["item_id"],
        "state": "released",
        "revision": 3,
    }
    assert world.events("metric") == ["released"]


async def test_a_releases_rewrite_screens_with_reads_that_see_its_decision(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The rewrite's screen reads the decision the release just stored: under sequential
    reads, or a replica that has not caught up holds the value again."""
    seen: list[bool] = []

    async def decisions_for(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        seen.append(ch.sequential_reads_active())
        return {}

    async def upsert(body: Any, **kwargs: Any) -> Any:
        await writes.screened_body(body)
        return SimpleNamespace(written=True, revision=3)

    async def hold_key() -> bytes:
        return b"k" * 32

    async def screen_open() -> bool:
        return True

    monkeypatch.setattr(store, "decisions_for", decisions_for)
    monkeypatch.setattr(writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(screening, "hold_key", hold_key)
    monkeypatch.setattr(screening, "screen_open", screen_open)
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert (out.rewritten, seen) == (True, [True])


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_a_decision_whose_rewrite_fails_is_audited_and_a_repeat_finishes_it(
    world: World, action: str
) -> None:
    """The decision stands once stored, and the document's next write applies it: its
    audit row is written although the rewrite after it fails, and a repeat stores no new
    decision and rewrites the head."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.upsert_error = BackendUnavailableError("The embedder did not answer.")
    with pytest.raises(BackendUnavailableError):
        await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    ((decision,),) = world.events("insert")
    ((event, audited),) = world.events("audit")
    assert event == "knowledge.source.held" and audited["actor"] == "user:admin"
    subject = audited["subject"]
    assert (subject["action"], subject["state"], subject["revision"]) == (
        action,
        decision["state"],
        0,
    )
    assert world.events("purge") == world.events("drop") == []
    world.rows = {held["item_id"]: {**decision, "version": 101}}
    world.upsert_error = None
    out = await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    assert len(world.events("insert")) == 1 and len(world.events("upsert")) == 2
    assert (out.state, out.rewritten, out.revision) == (decision["state"], True, 3)
    assert world.events("audit")[-1][1]["subject"]["revision"] == 3
    assert len(world.events("purge")) == (action == "purge")


async def test_a_purge_whose_older_versions_fail_to_go_is_audited_at_its_rewrite(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def purge(*_: Any, **__: Any) -> Any:
        raise BackendUnavailableError("The store did not answer.")

    monkeypatch.setattr(document_purge, "purge_documents", purge)
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    with pytest.raises(BackendUnavailableError):
        await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    ((_, audited),) = world.events("audit")
    assert (audited["subject"]["state"], audited["subject"]["revision"]) == ("purged", 3)


async def test_a_release_of_a_purged_item_is_refused(world: World) -> None:
    held = row(1, state="purged", sealed_span="")
    world.rows = {held["item_id"]: held}
    with pytest.raises(ValidationError) as caught:
        await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert caught.value.to_detail()["reason"] == "held_item_purged"
    assert world.events("insert") == world.events("audit") == []


async def test_a_repeated_release_answers_the_stored_state(world: World) -> None:
    held = row(1, state="released")
    world.rows = {held["item_id"]: held}
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert (out.state, out.rewritten) == ("released", False)
    assert world.events("insert") == world.events("upsert") == []


@pytest.mark.parametrize("moved", ["revision", "race"])
async def test_a_moved_head_leaves_the_decision_to_the_next_write(world: World, moved: str) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER}", revision=3 if moved == "revision" else 2)}
    if moved == "race":
        world.upsert_error = HeadMoved("moved")
    out = await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    assert (out.state, out.rewritten, out.revision) == ("released", False, 0)
    assert world.events("insert")[0][0]["state"] == "released"
    assert len(world.events("upsert")) == (moved == "race")


async def test_an_unopenable_value_answers_a_configuration_fault_and_writes_nothing(
    world: World,
) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.sealed_opens = False
    with pytest.raises(BackendUnavailableError) as caught:
        await call(action="release", item_id=held["item_id"], confirm=held["item_id"])
    detail = caught.value.to_detail()
    assert (detail["reason"], detail["retryable"]) == ("sealing_unavailable", False)
    assert "retry_after_s" not in detail
    assert caught.value.headers() is None
    assert world.events("insert") == world.events("audit") == []


async def test_a_purge_masks_and_deletes_the_versions_older_than_its_decision(
    world: World,
) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    out = await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    assert world.events("holds") == [("docs", [URI], "delete")]
    ((decision,),) = world.events("insert")
    assert (decision["state"], decision["sealed_span"], decision["preview"]) == ("purged", "", "")
    assert decision["decided_by"] == ""
    body, kwargs = world.events("upsert")[0]
    assert body.content == f"use {screen.mask('github_token')} here"
    assert (kwargs["review_route"], kwargs["carry_original"]) == ("internal:held-purge", False)
    path, recorded = world.events("removal")[0]
    assert path == "knowledge.source.held"
    assert recorded["body"]["item_id"] == held["item_id"] and recorded["body"]["below"] == 3
    order = [k for k, _ in world.log if k in ("removal", "insert", "purge", "drop", "removal_end")]
    assert order == ["insert", "removal", "purge", "drop", "removal_end"]
    assert world.events("purge")[0] == ([URI], {"below_revision": {URI: 3}, "vectors": "now"})
    # Only the versions older than the decision go.
    assert world.events("drop") == [(URI, held["match_hmac"], 101)]
    (removed,), kw = world.events("audit_removed")[0]
    assert (removed.cause, removed.older_versions, kw["pass_id"]) == (
        "held_purge",
        True,
        held["item_id"],
    )
    assert (out.state, out.rewritten, out.revision) == ("purged", True, 3)
    assert world.events("audit")[0][1]["subject"]["state"] == "purged"
    assert world.events("metric") == ["purged"]


async def test_a_purge_whose_rewrite_loses_a_race_keeps_its_decision(world: World) -> None:
    """Another write moves the head during the rewrite: the purge goes below the head it
    read, which the item's own row is at. The drop still stops at the decision's own
    version, never past it."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.upsert_error = HeadMoved("moved")
    out = await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    ((decision,),) = world.events("insert")
    assert decision["state"] == "purged"
    assert world.events("purge")[0][1]["below_revision"] == {URI: 2}
    assert world.events("drop") == [(URI, held["match_hmac"], 101)]
    assert (out.state, out.rewritten, out.revision) == ("purged", False, 2)


async def test_a_repeated_purge_finishes_what_an_interrupted_one_left(world: World) -> None:
    held = row(1, state="purged", sealed_span="", preview="")
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {screen.mask('github_token')} here", revision=3)}
    out = await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    assert world.events("upsert") == []
    assert world.events("purge")[0][1]["below_revision"] == {URI: 3}
    # No new decision: the drop stops at the stored one's version.
    assert world.events("drop") == [(URI, held["match_hmac"], 10)]
    assert (out.state, out.rewritten, out.revision) == ("purged", False, 3)


async def test_a_purge_of_a_released_item_is_refused(world: World) -> None:
    held = row(1, state="released")
    world.rows = {held["item_id"]: held}
    with pytest.raises(ValidationError) as caught:
        await call(action="purge", item_id=held["item_id"], confirm=held["item_id"])
    assert caught.value.to_detail()["reason"] == "held_item_released"
    assert world.events("removal") == []


@pytest.mark.parametrize("confirm", [False, True])
async def test_a_purge_of_a_document_on_legal_hold_is_refused_and_writes_nothing(
    world: World, confirm: bool
) -> None:
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.heads = {URI: head(f"use {PLACEHOLDER} here")}
    world.on_hold = True
    with pytest.raises(LegalHoldError) as caught:
        await call(
            action="purge", item_id=held["item_id"], confirm=held["item_id"] if confirm else ""
        )
    assert caught.value.to_detail()["code"] == "LEGAL_HOLD"
    assert world.events("holds") == [("docs", [URI], "delete")]
    assert world.events("insert") == world.events("upsert") == world.events("removal") == []
    assert world.events("purge") == world.events("drop") == world.events("audit") == []


@pytest.mark.parametrize("action", ["release", "purge"])
async def test_no_decision_is_stored_while_a_replica_would_purge_it(
    world: World, action: str
) -> None:
    """A replica of the build before deletes decisions below a purge's floor: a release
    and a purge wait for the fleet, and a list does not."""
    held = row(1)
    world.rows = {held["item_id"]: held}
    world.fleet_behind = {HELD_DECISIONS_MIGRATION}
    with pytest.raises(OverloadedError) as caught:
        await call(action=action, item_id=held["item_id"], confirm=held["item_id"])
    detail = caught.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert world.events("fleet") == [HELD_DECISIONS_MIGRATION]
    assert world.events("item") == world.events("insert") == world.events("audit") == []
    await call()
    assert world.events("fleet") == [HELD_DECISIONS_MIGRATION]


async def test_before_every_replica_screens_the_op_refuses(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(screening, "require_open", REQUIRE_OPEN)
    monkeypatch.setattr(screening, "screen_open", closed)
    with pytest.raises(OverloadedError) as caught:
        await call()
    detail = caught.value.to_detail()
    assert (detail["reason"], detail["retry_after_s"]) == ("rollout_incomplete", 30)
    assert world.events("listed") == []
