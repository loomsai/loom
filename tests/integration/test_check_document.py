"""Checking whether one document was deleted, on the real schema: `audit.list` with
`document` (an address, or a Drive or Slack link), or with `document_source` and
`document_day`, answers the rows its writers left about that document, and only to a
namespace admin.

A defect these fail on: a removal row without its address hash, item time, cause or pass
id, or with the title or the address; a writer's row the match misses (a person's
delete, an exclusion, a release leg's delete); a Slack permalink that matches no thread
because the team id is read from the source's row alone while an older build left it
empty, or from active sources alone; the day lookup reading the wrong day; and a
non-admin reading the rows.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import dataclasses
import json
import uuid
from datetime import datetime
from typing import Any

import httpx

from server.core import pg
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.api.models_sources import KnowledgeSourceExcludeInput
from server.knowledge.app import document_removals, hold_release, removal_audit, sources, writes
from server.knowledge.app.removal_audit import PURGED, REMOVED, RemovedRow, address_sha256
from server.knowledge.app.source_exclusions import exclude_audit_subject
from server.knowledge.domain.removals import Decided, NoHolds, Removal
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.knowledge.workers import document_purge as worker
from server.observability import audit
from tests.integration._eventually import eventually
from tests.integration._in_process import stores
from tests.integration._resources import unique_org

TITLE = "Board prep, privileged"
ACTOR = "worker:knowledge-source-sync"
TEAM = "T0123ABCD"
THREAD = f"slack://{TEAM}/C0123ABCD/1701234567.123456"
PERMALINK = "https://acme.slack.com/archives/C0123ABCD/p1701234567123456"


async def _post(base: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    async with httpx.AsyncClient(base_url=base, timeout=30.0) as c:
        return await c.post(f"/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"})


def _scope() -> tuple[str, str]:
    return unique_org("check-doc"), f"legal-{uuid.uuid4().hex[:6]}"


def _admin(mint: Any, org: str, ns: str) -> str:
    return mint(org=org, namespaces=[ns], roles=["admin", "writer"], subject="ana@acme.com")


async def _rows(base: str, token: str, org: str, ns: str, **check: str) -> list[dict[str, Any]]:
    r = await _post(base, token, "audit.list", {"org": org, "namespace": ns, "limit": 100, **check})
    assert r.status_code == 200, r.text[:300]
    body = r.json()
    assert not set(body.get("ignored_args") or ()) & {"document", "document_source", "document_day"}
    return body["rows"]


def _types(rows: list[dict[str, Any]]) -> list[str]:
    return sorted(str(r["event_type"]) for r in rows)


async def _found(
    base: str, token: str, org: str, ns: str, want: list[str], **check: str
) -> list[dict[str, Any]]:
    async def matched() -> list[dict[str, Any]]:
        rows = await _rows(base, token, org, ns, **check)
        return rows if _types(rows) == want else []

    return await eventually(matched, description=f"{want} for {check}")


async def _removed(
    org: str, ns: str, uri: str, item_time: datetime | None, *, source: str = ""
) -> None:
    """The removal and purge rows of `uri`, as their writer emits them; the caller holds
    `stores()`."""
    row = RemovedRow(org, ns, uri, "meeting_transcript", item_time, "retention", source)
    await removal_audit.audit_removed([row], event_type=REMOVED, pass_id="p_r1", actor=ACTOR)
    await removal_audit.audit_removed([row], event_type=PURGED, pass_id="p_p1", actor=ACTOR)


async def test_a_retention_removal_is_found_by_its_address(control_plane_url: str, mint_test_token):
    """AC-G43: the removal's rows name the document by its hash, item type, cause and pass
    id, never its title or address, and `document` finds them; a document never deleted
    has no row."""
    org, ns = _scope()
    uri = f"notes/board-prep-{uuid.uuid4().hex[:6]}.md"
    async with stores():
        await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=org, namespace=ns, source_uri=uri, content="Prep.", title=TITLE
            )
        )
        await document_removals.privacy_remove(
            org,
            ns,
            [uri],
            cause="retention",
            source=None,
            pass_id="p_t1",
            actor=ACTOR,
            held=NoHolds(),
            decided=Decided("retention"),
        )
        records = await document_removals.removals_where(org, ns, state="removed", limit=10)
        await worker._purge_batch(org, ns, records, "p_t2")
    admin = _admin(mint_test_token, org, ns)
    rows = await _found(
        control_plane_url,
        admin,
        org,
        ns,
        ["knowledge.document.purged", "knowledge.document.removed"],
        document=uri,
    )
    for r in rows:
        assert TITLE not in r["subject"] and uri not in r["subject"]
        assert address_sha256(uri) in r["subject"]
    removal = json.loads(next(r for r in rows if r["event_type"] == REMOVED)["subject"])
    assert (removal["cause"], removal["pass_id"], removal["item_type"]) == (
        "retention",
        "p_t1",
        "other_document",
    )
    never = f"notes/never-{uuid.uuid4().hex}.md"
    assert await _rows(control_plane_url, admin, org, ns, document=never) == []


async def test_a_recording_source_s_transcripts_are_found_by_meeting_day(
    control_plane_url: str, mint_test_token
) -> None:
    org, ns = _scope()
    uri = f"https://api.zoom.us/v2/meetings/{uuid.uuid4().hex}==/recordings"
    async with stores():
        await _removed(org, ns, uri, datetime(2026, 11, 4, 15), source="board-calls")
    admin = _admin(mint_test_token, org, ns)
    day = {"document_source": "board-calls"}
    rows = await _found(
        control_plane_url,
        admin,
        org,
        ns,
        ["knowledge.document.purged", "knowledge.document.removed"],
        **day,
        document_day="2026-11-04",
    )
    assert {json.loads(r["subject"])["address_sha256"] for r in rows} == {address_sha256(uri)}
    assert await _rows(control_plane_url, admin, org, ns, **day, document_day="2026-11-03") == []
    weekly = {"document_source": "weekly", "document_day": "2026-11-04"}
    assert await _rows(control_plane_url, admin, org, ns, **weekly) == []


async def test_a_delete_an_exclusion_and_a_release_are_found(
    control_plane_url: str, mint_test_token
):
    org, ns = _scope()
    admin = _admin(mint_test_token, org, ns)
    deleted, excluded, released = (f"docs://{n}-{uuid.uuid4().hex[:6]}.md" for n in "abc")
    # A person's delete: the transport's row holds the clear address.
    r = await _post(
        control_plane_url,
        admin,
        "knowledge.upsert",
        {"org": org, "namespace": ns, "source_uri": deleted, "content": "Draft.", "title": TITLE},
    )
    assert r.status_code == 200, r.text[:300]
    r = await _post(
        control_plane_url,
        admin,
        "knowledge.delete",
        {"org": org, "namespace": ns, "source_uri": deleted},
    )
    assert r.status_code == 200, r.text[:300]

    add = KnowledgeSourceExcludeInput(org=org, namespace=ns, name="decks", add=[excluded])
    subject = exclude_audit_subject(add, {"name": "decks", "excluded": 1, "retired": []})
    record = Removal(
        removal_id="r1",
        kind="removal",
        cause="retention",
        state="deferred",
        source_name="decks",
        item_type="other_document",
        item_time=None,
        hold_ids=(1,),
        pass_id="p_h1",
        source_uri=released,
        address_sha256=address_sha256(released),
    )
    async with stores():
        await audit.emit(
            "knowledge.source.exclude", org=org, namespace=ns, actor="ana", subject=subject
        )
        await hold_release._audit_retired(org, ns, [record], "p_h2")
    await _found(control_plane_url, admin, org, ns, ["knowledge.delete"], document=deleted)
    await _found(control_plane_url, admin, org, ns, ["knowledge.source.exclude"], document=excluded)
    (row,) = await _found(
        control_plane_url, admin, org, ns, ["knowledge.delete"], document=released
    )
    assert json.loads(row["subject"])["reason"] == "legal_hold_released"


def _slack_source(org: str, ns: str, name: str, config: dict[str, Any]) -> KnowledgeSource:
    return KnowledgeSource(
        org=org, namespace=ns, name=name, kind="slack", source_id=str(uuid.uuid4()), config=config
    )


async def test_a_slack_permalink_finds_a_thread_removal(
    control_plane_url: str, mint_test_token
) -> None:
    """The source's row names the team: the permalink's thread address is matched."""
    org, ns = _scope()
    async with stores():
        await sources_store.insert_source(_slack_source(org, ns, "eng-chat", {"team_id": TEAM}))
        await _removed(org, ns, THREAD, datetime(2023, 11, 29, 4, 29), source="eng-chat")
    admin = _admin(mint_test_token, org, ns)
    await _found(
        control_plane_url,
        admin,
        org,
        ns,
        ["knowledge.document.purged", "knowledge.document.removed"],
        document=PERMALINK,
    )


async def test_the_team_id_is_read_from_the_sync_state_when_the_row_holds_none() -> None:
    """A row an older build rewrote holds no team id; the sync state's `slack_config` copy
    still names it. A Slack source with neither names no team."""
    org, ns = _scope()
    src = _slack_source(org, ns, "eng-chat", {})
    bare = _slack_source(org, ns, "ops-chat", {})
    async with stores():
        before = await sources.slack_team_ids(org, ns)
        await sources_store.insert_source(src)
        await sources_store.insert_source(bare)
        await sources_store.write_state(
            org,
            ns,
            src.name,
            source_id=src.source_id,
            state_value="ok",
            detail={"slack_config": {"team_id": TEAM, "backfill_days": 30}},
        )
        after = await sources.slack_team_ids(org, ns)
    assert (before, after) == ((), (TEAM,)), pg.enabled()


async def test_a_removed_slack_source_still_names_its_team() -> None:
    """A thread removal outlives its source: the inactive row a removed source leaves
    still names the team its permalinks resolve by."""
    org, ns = _scope()
    removed = dataclasses.replace(
        _slack_source(org, ns, "old-chat", {"team_id": TEAM}), active=False
    )
    async with stores():
        await sources_store.insert_source(removed)
        found = await sources.slack_team_ids(org, ns)
    assert found == (TEAM,), pg.enabled()


async def test_only_a_namespace_admin_checks_a_document(
    control_plane_url: str, mint_test_token
) -> None:
    org, ns = _scope()
    async with stores():
        await _removed(org, ns, "docs://contract.pdf", None)
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="val@acme.com")
    for check in (
        {"document": "docs://contract.pdf"},
        {"document_source": "a", "document_day": "2026-11-04"},
    ):
        r = await _post(
            control_plane_url, viewer, "audit.list", {"org": org, "namespace": ns, **check}
        )
        assert r.status_code == 403 and r.json()["detail"]["code"] == "AUTH_INSUFFICIENT", r.text[
            :300
        ]
    r = await _post(
        control_plane_url, viewer, "audit.list", {"org": org, "document": "docs://contract.pdf"}
    )
    assert r.status_code == 422, r.text[:300]
