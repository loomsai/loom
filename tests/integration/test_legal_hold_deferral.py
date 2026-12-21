"""Background deletions under legal hold against a running server, under either memory
authority (CI runs the file in the ClickHouse parts and in `integration-postgres`): a
removed source's held document stays readable and waits on the hold, a release with
the dry run's hash lets the release leg retire it restorably, a deferral added after
the preview makes the release stale, a document another hold keeps waits on, a document
a person rewrote during the hold stays, and the retired-version purge keeps a held
document's older versions.

Holds are seeded into loom.legal_holds directly: this build places none. Documents are
written in this process as the sync worker writes them; the sync worker's retirement of
the removed source, the release leg and the purge run in this process, each on this
test's namespace only, so another test's records are left alone. Skips without
LOOM_CH_HOST.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import document_removals, hold_release, legal_holds, source_sync, writes
from server.knowledge.app.hold_release import LegResult
from server.knowledge.domain.removals import Decided, Removal
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
from server.knowledge.store import retired_purge as purge_store
from server.knowledge.workers import retired_purge as purge_worker
from server.memory.domain.provenance import pipeline_actor
from tests.integration._in_process import run
from tests.integration._resources import unique_org
from tests.integration._sources import CONFIG, retirement, seed_source

NAME = "weekly-planning"
COLUMNS = [
    "org",
    "namespace",
    "hold_no",
    "state",
    "reason",
    "targets",
    "placed_by",
    "placed_at",
    "updated_by",
    "updated_at",
    "version",
]


def _seed_hold(ch_client: Any, org: str, ns: str, no: int, *targets: tuple[str, str]) -> None:
    """One active hold: the columns a hold needs; the rest take their defaults."""
    now = datetime.now(UTC).replace(tzinfo=None)
    ch_client.insert(
        "loom.legal_holds",
        [
            [
                org,
                ns,
                no,
                "active",
                "Matter 2026-14",
                [(k, v, "") for k, v in targets],
                "human:ana@acme.com",
                now,
                "human:ana@acme.com",
                now,
                time.time_ns(),
            ]
        ],
        column_names=COLUMNS,
    )


class _Api:
    """A namespace admin's calls to the server under test."""

    def __init__(self, url: str, token: str, org: str, ns: str) -> None:
        self.url, self.org, self.ns = url, org, ns
        self.headers = {"Authorization": f"Bearer {token}"}

    def call(self, op: str, **body: Any) -> httpx.Response:
        sent = {"org": self.org, "namespace": self.ns, **body}
        return httpx.post(f"{self.url}/v1/{op}", json=sent, headers=self.headers, timeout=60.0)

    def ok(self, op: str, **body: Any) -> dict[str, Any]:
        r = self.call(op, **body)
        assert r.status_code == 200, r.text[:400]
        return r.json()

    def live(self, uri: str) -> bool:
        got = self.ok("knowledge.get", source_uri=uri)
        return bool(got.get("found")) and not got.get("superseded")


def _api(url: str, mint: Any, org: str, ns: str) -> _Api:
    token = mint(org=org, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    return _Api(url, token, org, ns)


async def _sync_write(org: str, ns: str, uri: str, text: str) -> None:
    """A document as the sync worker writes one: imported, tagged with its source."""
    with pipeline_actor(SYNC_WORKER_ACTOR):
        out = await writes.handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=org,
                namespace=ns,
                source_uri=uri,
                content=text,
                title=uri,
                tags=[f"source:{NAME}"],
                source_class="imported",
            )
        )
    assert out.written, out


def _write(org: str, ns: str, *uris: str) -> None:
    async def write() -> None:
        for uri in uris:
            await _sync_write(org, ns, uri, f"Planning notes of {uri}.\n\nThey name the launch.")

    run(write)


def _defer(org: str, ns: str, uri: str, *holds: int) -> None:
    """A `source_retired` deferral, as a removed source's retirement writes one."""
    run(
        lambda: document_removals.defer_restorable(
            org,
            ns,
            {uri: holds},
            cause="source_retired",
            source_name=NAME,
            pass_id="p_test",
            actor=SYNC_WORKER_ACTOR,
            decided=Decided("source_removed"),
        )
    )


def _records(org: str, ns: str, state: str) -> list[Removal]:
    return run(lambda: document_removals.removals_where(org, ns, state=state, limit=100))


def _leg(org: str, ns: str) -> LegResult:
    """One release leg pass over this namespace."""

    async def leg() -> LegResult:
        result = LegResult()
        held = await legal_holds.held_set(org, ns)
        await hold_release.run_namespace(org, ns, held, start="", pass_id="p_leg", result=result)
        return result

    return run(leg)


def _release(api: _Api, hold_id: str) -> dict[str, Any]:
    """A release confirmed with its dry run's hash."""
    preview = api.ok("knowledge.legal_hold.release", hold_id=hold_id, dry_run=True)
    digest = preview["would_run"]["preview_sha256"]
    return api.ok(
        "knowledge.legal_hold.release", hold_id=hold_id, confirm=hold_id, preview_sha256=digest
    )


def test_a_removed_sources_held_document_waits_and_a_release_removes_it_for_good(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("lhdefer"), uuid.uuid4().hex[:6]
    ns = f"lhd-{tag}"
    held, later = f"doc://held-{tag}.md", f"doc://later-{tag}.md"
    free = [f"doc://free-{i}-{tag}.md" for i in range(3)]
    api = _api(control_plane_url, mint_test_token, org, ns)
    seed_source(ch_client, org, ns, NAME)
    _write(org, ns, held, *free)
    _seed_hold(ch_client, org, ns, 1, ("document", held), ("document", later))

    # The request removes the free copies for good before it answers; the held one waits.
    removed = api.ok("knowledge.source.remove", name=NAME, confirm=NAME, delete_documents=True)
    assert (removed["documents_pending"], removed["documents_on_hold"]) == (0, 1)
    assert removed["change_id"].startswith("pc_")
    assert api.live(held) and not any(api.live(u) for u in free)
    (record,) = _records(org, ns, "deferred")
    assert (record.source_uri, record.cause, record.hold_ids) == (held, "source_removed", (1,))
    # The held copy keeps the name while the request is on the row.
    again = {"name": NAME, "kind": "gdrive", "config": CONFIG, "credential": "{}"}
    refused = api.call("knowledge.source.add", **again)
    assert refused.status_code == 422, refused.text[:400]
    assert refused.json()["detail"]["code"] == "SOURCE_DELETE_PENDING"
    run(lambda: source_sync.run_sync(org=org, namespace=ns, only=NAME))
    assert api.live(held)
    assert retirement(ch_client, org, ns, "pending_delete") == [(False,)]

    got = api.ok("knowledge.legal_hold.get", hold_id="H-1", waiting_only=True)
    assert got["hold"]["deferred_deletions"] == {"source_removed": 1}
    assert [(d["source_uri"], d["deferred_cause"]) for d in got["documents"]] == [
        (held, "source_removed")
    ]

    preview = api.ok("knowledge.legal_hold.release", hold_id="H-1", dry_run=True)
    assert preview["would_run"]["deferred_deletions"] == {"source_removed": 1}
    stale_hash = preview["would_run"]["preview_sha256"]
    assert len(stale_hash) == 64
    # A second deferral after the preview: the release with its hash is stale.
    _write(org, ns, later)
    _defer(org, ns, later, 1)
    stale = api.call(
        "knowledge.legal_hold.release", hold_id="H-1", confirm="H-1", preview_sha256=stale_hash
    )
    assert stale.status_code == 409, stale.text[:400]
    assert stale.json()["detail"]["reason"] == "preview_stale"
    assert api.ok("knowledge.legal_hold.get", hold_id="H-1")["hold"]["state"] == "active"

    assert _release(api, "H-1")["released"] is True
    leg = _leg(org, ns)
    assert (leg.released, leg.cancelled, leg.kept) == (2, 0, 0)
    assert not api.live(held) and not api.live(later)
    # Every record names the source's removal: the removal for good's of the held and the
    # free copies, and the release's of the copy deferred after it.
    removed = _records(org, ns, "removed")
    assert sorted((r.source_uri, r.cause) for r in removed) == sorted(
        [(u, "source_removed") for u in (held, *free)] + [(later, "source_retired")]
    )
    assert {r.mechanism for r in removed} == {"source_removed"}
    waiting = api.ok("knowledge.legal_hold.get", hold_id="H-1", waiting_only=True)
    assert waiting["documents"] == []
    # The removal for good is final; the restorable retirement restores.
    gone = api.ok("knowledge.restore", source_uri=held)
    assert (gone["restored"], gone["reason"], gone["purge_cause"]) == (
        False,
        "purged",
        "source_removed",
    )
    assert api.ok("knowledge.restore", source_uri=later)["restored"] is True and api.live(later)


def test_a_document_another_hold_keeps_waits_after_a_release(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("lhdefer"), uuid.uuid4().hex[:6]
    ns, uri = f"lhd-two-{tag}", f"doc://both-{tag}.md"
    api = _api(control_plane_url, mint_test_token, org, ns)
    _write(org, ns, uri)
    _seed_hold(ch_client, org, ns, 1, ("document", uri))
    _seed_hold(ch_client, org, ns, 2, ("document", uri))
    _defer(org, ns, uri, 1, 2)

    preview = api.ok("knowledge.legal_hold.release", hold_id="H-1", dry_run=True)
    assert preview["would_run"]["still_held"] == [{"hold_id": "H-2", "documents": 1}]
    assert preview["would_run"]["deferred_deletions"] == {}
    # Nothing waits on H-1 alone: the release applies without a confirm.
    assert api.ok("knowledge.legal_hold.release", hold_id="H-1")["released"] is True
    leg = _leg(org, ns)
    assert (leg.released, leg.cancelled) == (0, 0)
    assert [r.source_uri for r in _records(org, ns, "deferred")] == [uri]
    assert api.live(uri)


def test_a_document_a_person_rewrote_during_the_hold_stays(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    org, tag = unique_org("lhdefer"), uuid.uuid4().hex[:6]
    ns, uri = f"lhd-own-{tag}", f"doc://edited-{tag}.md"
    api = _api(control_plane_url, mint_test_token, org, ns)
    _write(org, ns, uri)
    _seed_hold(ch_client, org, ns, 1, ("document", uri))
    _defer(org, ns, uri, 1)
    # The person keeps the source's tag: a write that drops it is refused while held.
    edited = "Planning notes, corrected by hand.\n\nThey name the date."
    api.ok("knowledge.upsert", source_uri=uri, content=edited, tags=[f"source:{NAME}"])

    assert _release(api, "H-1")["released"] is True
    leg = _leg(org, ns)
    assert (leg.released, leg.cancelled) == (0, 1)
    assert [r.source_uri for r in _records(org, ns, "cancelled")] == [uri]
    got = api.ok("knowledge.get", source_uri=uri)
    assert got["found"] and edited.split("\n")[0] in got["content"]


class _OwnOrg:
    """The server's client for a purge pass over one organization: the walk's rows of
    other organizations are dropped, and every delete must name this one."""

    def __init__(self, ch: Any, org: str) -> None:
        self._ch, self._org = ch, org

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await self._ch.query_all(sql, params=params, **kw)
        if "FROM loom.chunk_supersessions FINAL" in sql:
            return [r for r in rows if r["org"] == self._org]
        return rows

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        assert params is not None and params["org"] == self._org
        await self._ch.execute(sql, params=params, **kw)


async def _purge_org(org: str) -> purge_worker.Purged:
    """One retired-version purge from the organization's first key, its cutoff past
    every version retired so far; a pass another test's mutation stopped runs again."""
    ch = get_client()
    own = _OwnOrg(ch, org)
    later = naive_utc_now() + timedelta(days=200)
    result = purge_worker.Purged(after=(org, "", "", "", 0))
    for _ in range(20):
        result = await purge_worker.purge(own, now=later, window_s=86400, after=result.after)
        if result.stopped != "mutation":
            break
        for _ in range(240):
            if not await purge_store.unfinished_mutations(ch):
                break
            await asyncio.sleep(0.5)
    return result


def _old_chunks(ch_client: Any, org: str, ns: str, uri: str) -> int:
    """Chunk rows of the address below its newest version."""
    return int(
        ch_client.query(
            "SELECT count() FROM loom.chunks WHERE org = {o:String} AND namespace = {n:String}"
            " AND source_uri = {u:String} AND doc_version < (SELECT max(doc_version)"
            " FROM loom.chunks WHERE org = {o:String} AND namespace = {n:String}"
            " AND source_uri = {u:String})",
            parameters={"o": org, "n": ns, "u": uri},
        ).result_rows[0][0]
    )


def test_the_retired_version_purge_keeps_a_held_documents_older_versions(
    ch_client: Any,
) -> None:
    org, tag = unique_org("lhdefer"), uuid.uuid4().hex[:6]
    held_ns, free_ns = f"lhd-ver-{tag}", f"lhd-free-{tag}"
    uri = f"doc://plan-{tag}.md"

    async def write_twice() -> None:
        for ns in (held_ns, free_ns):
            await _sync_write(org, ns, uri, "The first plan names the launch in March.")
            await _sync_write(org, ns, uri, "The second plan names the launch in May.")

    run(write_twice)
    _seed_hold(ch_client, org, held_ns, 1, ("document", uri))
    ch_client.command("OPTIMIZE TABLE loom.documents FINAL")
    assert _old_chunks(ch_client, org, held_ns, uri) > 0
    assert _old_chunks(ch_client, org, free_ns, uri) > 0

    result = run(lambda: _purge_org(org))
    assert result.stopped == "", result
    assert _old_chunks(ch_client, org, held_ns, uri) > 0
    assert _old_chunks(ch_client, org, free_ns, uri) == 0
