"""Removal requests on the real schema: a viewer asks to remove a meeting, their words in
it or a decision mined from it, and reads what was done; an admin reads who asked and the
meeting a decision cites, declines, and resolves with a document action that reads
`taken` until the item's privacy removal record is `removed`: a series rule's pending
hour until the governance pass removes the meeting, a held meeting until its release,
and a meeting deleted for good at once. A speaker erasure started with the request's
`report_id` resolves it when its saga completes, or, when a hold kept a document, once
the hold's release finishes it.

A defect these fail on: a second request filed for one asked again, a requester's email
or a cited meeting served to someone who is not an admin, a declined request that does
not open again when asked again, a document action resolved before Loom removed the
item, a request the removal record's change does not settle, the item's address served
on a read, an erasure's finish that misses the request it took or resolves it twice, and
a request resolved while the erasure's held document still holds the person's words.
The cross-namespace answers of the request are in test_cross_principal_leakage.py.

The meetings, decisions and removal records are written in-process, as are the
governance pass and the hold's release leg; the requests, the admins' actions and the
saga go to the server. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Collection
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.knowledge.domain import reports as rules
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.removals import Decided
from tests.integration import _lineage as lineage
from tests.integration import _speakers
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ANA = "ana@acme.com"
OLGA = "olga@acme.com"
# A recording source and the series a rule keeps out (test_source_rules.py's).
SOURCE = "board-calls"
SERIES = "84512345678"
# A meeting's speakers, Ana by the email a speaker erasure matches.
SPEAKER = Participant("Ana Ruiz", "ana.ruiz@acme.test", "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("removal-request")


class _People:
    """Calls over HTTP as a person: Ana reads the namespace, Olga administers it."""

    def __init__(self, url: str, org: str, ns: str, mint: Callable[..., str]) -> None:
        self.url, self.org, self.ns, self.mint = url, org, ns, mint

    async def post(
        self, who: str, op: str, *, role: str = "viewer", ns: str = "", **body: Any
    ) -> httpx.Response:
        namespace = ns or self.ns
        token = self.mint(
            org=self.org,
            namespaces=[namespace],
            roles=[role],
            subject=who,
            is_service_account=False,
        )
        async with httpx.AsyncClient(
            base_url=self.url, headers={"Authorization": f"Bearer {token}"}, timeout=120
        ) as client:
            return await client.post(
                f"/v1/{op}", json={"org": self.org, "namespace": namespace, **body}
            )

    async def call(self, who: str, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(who, op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out

    async def ask(
        self, target: dict[str, str], remove_what: str, note: str = "", who: str = ANA
    ) -> str:
        out = await self.call(
            who,
            "knowledge.reports.request_removal",
            target=target,
            remove_what=remove_what,
            note=note,
        )
        return str(out["report_id"])

    async def read(self, who: str, report_id: str, role: str = "viewer") -> dict[str, Any]:
        out = await self.call(who, "knowledge.reports.get", role=role, report_id=report_id)
        assert out["found"], out
        report: dict[str, Any] = out["report"]
        return report

    async def act(self, report_id: str, **body: Any) -> httpx.Response:
        return await self.post(
            OLGA, "knowledge.reports.update", role="admin", report_id=report_id, **body
        )

    async def admin(self, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(OLGA, op, role="admin", **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
        out: dict[str, Any] = r.json()
        return out

    async def rules_added(self, add: list[dict[str, Any]]) -> dict[str, Any]:
        """The source's rules changed as an admin confirms them: a dry run, then the
        confirm with the source's name and the hash."""
        at = {"name": SOURCE, "add": add}
        preview = await self.admin("knowledge.source.set_rules", **at, dry_run=True)
        sha = preview["would_delete"]["preview_sha256"]
        return await self.admin(
            "knowledge.source.set_rules", **at, confirm=SOURCE, preview_sha256=sha
        )

    async def settled(self, report_id: str, who: str = ANA) -> dict[str, Any]:
        """The request once a finisher resolved it."""

        async def resolved() -> dict[str, Any] | None:
            report = await self.read(who, report_id)
            return report if report["state"] == "resolved" else None

        return await eventually(
            resolved, max_wait=60, interval=0.5, description="the request resolved"
        )


def _reason(r: httpx.Response) -> str:
    return str((r.json().get("detail") or {}).get("reason"))


async def test_a_viewer_asks_and_reads_the_decline_and_asks_again(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    ns = f"rr-{uuid.uuid4().hex[:6]}"
    uri = await lineage.add_meeting(org, ns)
    await lineage.add(org, ns, "docs/plain.md")
    people = _People(control_plane_url, org, ns, mint_test_token)

    report_id = await people.ask({"source_uri": uri}, "my_words", note="Please remove me.")
    assert await people.ask({"source_uri": uri}, "my_words", note="Again.") == report_id
    from server.knowledge.app.report_counts import open_report_counts

    assert (await open_report_counts(org, ns)).remove == 1

    # A document that is no meeting or chat is refused.
    plain = await people.post(
        ANA,
        "knowledge.reports.request_removal",
        target={"source_uri": "docs/plain.md"},
        remove_what="item",
    )
    assert (plain.status_code, _reason(plain)) == (422, "not_discussion")

    mine = await people.read(ANA, report_id)
    assert (mine["kind"], mine["remove_what"], mine["state"]) == ("remove", "my_words", "open")
    assert (mine["requester_email"], mine["resolution_action"]) == ("", None)
    assert mine["problem"] == "Please remove me."
    admin = await people.read(OLGA, report_id, role="admin")
    assert admin["requester_email"] == ANA

    live = await people.act(report_id, action="resolve", resolution_action={"kind": "excluded"})
    assert (live.status_code, _reason(live)) == (422, "removal_not_recorded")
    declined = await people.act(
        report_id,
        action="dismiss",
        resolution_action={"kind": "declined", "reason": "Kept for the audit."},
    )
    assert declined.status_code == 200 and declined.json()["state"] == "dismissed"
    told = await people.read(ANA, report_id)
    assert told["resolution_action"] == {
        "kind": "declined",
        "ref": "",
        "reason": "Kept for the audit.",
    }

    assert await people.ask({"source_uri": uri}, "my_words", note="Please look again.") == (
        report_id
    )
    again = await people.read(ANA, report_id)
    assert (again["state"], again["resolution_action"], again["problem"]) == (
        "open",
        None,
        "Please look again.",
    )


class _Held:
    """A legal hold on every document of `uris`."""

    def __init__(self, uris: Collection[str]) -> None:
        self.uris = set(uris)

    def covers(self, source_names: Any, source_uri: str) -> tuple[int, ...]:
        return (7,) if source_uri in self.uris else ()


async def test_a_rule_removal_reads_taken_until_the_held_meeting_is_removed(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    from server.knowledge.app import document_removals
    from server.knowledge.store import reports as reports_store

    ns = f"rr-{uuid.uuid4().hex[:6]}"
    uri = await lineage.add_meeting(org, ns)
    people = _People(control_plane_url, org, ns, mint_test_token)
    report_id = await people.ask({"source_uri": uri}, "item")
    rule = {"kind": "rule_added", "ref": "r_1"}

    unrecorded = await people.act(report_id, action="resolve", resolution_action=rule)
    assert (unrecorded.status_code, _reason(unrecorded)) == (422, "removal_not_recorded")

    removed = await document_removals.privacy_remove(
        org,
        ns,
        [uri],
        cause="rule",
        source=None,
        pass_id="p_rr",
        actor="worker:knowledge-retention",
        held=_Held([uri]),
        decided=Decided("rule"),
        rule_id="r_1",
    )
    assert removed.deferred == [uri]
    taken = await people.act(report_id, action="resolve", resolution_action=rule)
    assert taken.status_code == 200 and taken.json()["state"] == "taken"
    waiting = await people.read(ANA, report_id)
    assert (waiting["state"], waiting["resolution_action"]) == ("taken", {**rule, "reason": ""})
    assert waiting["assignee"] == OLGA

    # The hold is released: the record is written `removed`, and its hook settles the
    # request.
    record = await document_removals.removal_of(org, ns, uri)
    assert record is not None and record.state == "deferred"
    assert await document_removals.set_state(org, ns, [record], "removed") == [record]
    done = await people.read(ANA, report_id)
    assert done["state"] == "resolved"
    assert "address" not in done["resolution_action"] and uri not in json.dumps(
        done["resolution_action"]
    )
    stored = await reports_store.latest(org, ns, report_id)
    assert stored is not None
    assert json.loads(stored["resolution_action"])["address"] == uri


async def test_a_decision_s_meeting_is_shown_to_its_admins_alone(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    ns = f"rr-{uuid.uuid4().hex[:6]}"
    uri = await lineage.add_meeting(org, ns)
    (key,) = await lineage.mine(org, ns, uri)
    memory_id = str((await lineage.rows(org, ns))[key]["memory_id"])
    people = _People(control_plane_url, org, ns, mint_test_token)

    report_id = await people.ask({"memory_id": memory_id}, "item")
    mine = await people.read(ANA, report_id)
    assert (mine["target_kind"], mine["target_key"], mine["cited_document"]) == (
        "memory",
        key,
        "",
    )
    admin = await people.read(OLGA, report_id, role="admin")
    assert (admin["cited_document"], admin["requester_email"]) == (uri, ANA)


def _seed_source(ch_client: Any, org: str, ns: str) -> None:
    """A recording source of the series, as an add stores it (an add needs a reachable
    store)."""
    config = {"provider": "zoom", "ids": [SERIES]}
    row = [org, ns, SOURCE, str(uuid.uuid4()), "recording", json.dumps(config), "x", "ana", True]
    ch_client.insert(
        "loom.knowledge_sources",
        [row],
        column_names=[
            "org",
            "namespace",
            "name",
            "source_id",
            "kind",
            "config_json",
            "credential_enc",
            "created_by",
            "active",
        ],
    )


async def _series_transcript(org: str, ns: str, name: str) -> str:
    """A transcript of the series as a recording turn writes it; its address."""
    from server.knowledge.app import source_sync
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as store
    from server.memory.domain.provenance import pipeline_actor

    src = await store.get_source(org, ns, SOURCE)
    assert src is not None
    uri = f"https://acme.zoom.us/rec/{ns}/{name}"
    at = datetime.now(UTC) - timedelta(days=3)
    item = {"id": name, "name": uri, "modifiedTime": at.isoformat()}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await source_sync.write_document(
            src,
            item,
            uri,
            f"Speaker 1: the board reviewed item {name}.",
            ingested_format="transcript",
            extra_metadata={"source_item_type": "meeting_transcript", "source_meeting_id": SERIES},
            source_date=at.isoformat(),
        )
    return uri


def _due_now(ch_client: Any, org: str, ns: str, change_id: str) -> None:
    """The change's hour has passed: a newer version of its row, due a minute ago."""
    rows = ch_client.query(
        "SELECT * FROM loom.knowledge_source_changes FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_name = {name:String} "
        "AND change_id = {id:String}",
        parameters={"org": org, "ns": ns, "name": SOURCE, "id": change_id},
    )
    row = dict(zip(rows.column_names, rows.result_rows[0], strict=True))
    row["deletes_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    row["version"] = int(row["version"]) + 1
    ch_client.insert("loom.knowledge_source_changes", [list(row.values())], column_names=list(row))


async def test_a_series_rule_reads_taken_until_the_governance_pass_removes_the_meeting(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    from server.knowledge.workers import source_governance as worker

    ns = f"rr-{uuid.uuid4().hex[:6]}"
    _seed_source(ch_client, org, ns)
    uri = await _series_transcript(org, ns, "board-1")
    people = _People(control_plane_url, org, ns, mint_test_token)
    report_id = await people.ask({"source_uri": uri}, "item")

    # The series rule waits its hour: the meeting is a candidate, and the request waits.
    changed = await people.rules_added([{"kind": "meeting", "value": {"meeting_id": SERIES}}])
    [rule] = changed["rules"]
    [change] = changed["pending_changes"]
    action = {"kind": "rule_added", "ref": rule["rule_id"]}
    taken = await people.act(report_id, action="resolve", resolution_action=action)
    assert taken.status_code == 200 and taken.json()["state"] == "taken", taken.text[:300]
    assert (await people.read(ANA, report_id))["state"] == "taken"

    # Its hour has passed: the pass removes the meeting, and its record settles the request.
    _due_now(ch_client, org, ns, change["id"])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and (await people.read(ANA, report_id))["state"] == "taken":
        await worker.run_pass()
    done = await people.read(ANA, report_id)
    assert (done["state"], done["resolution_action"]) == ("resolved", {**action, "reason": ""})
    assert done["resolution_revision"] == ""


async def test_a_meeting_deleted_for_good_with_no_hold_resolves_at_once(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    ns = f"rr-{uuid.uuid4().hex[:6]}"
    _seed_source(ch_client, org, ns)
    uri = await _series_transcript(org, ns, "prep")
    people = _People(control_plane_url, org, ns, mint_test_token)
    report_id = await people.ask({"source_uri": uri}, "item")

    changed = await people.rules_added([{"kind": "document", "value": {"address": uri}}])
    assert changed["pending_changes"] == []
    [rule] = changed["rules"]
    action = {"kind": "deleted_for_good", "ref": rule["rule_id"]}
    resolved = await people.act(report_id, action="resolve", resolution_action=action)
    assert resolved.status_code == 200 and resolved.json()["state"] == "resolved"
    done = await people.read(ANA, report_id)
    assert (done["state"], done["resolution_action"]) == ("resolved", {**action, "reason": ""})


async def _speaker_meeting(org: str, ns: str) -> str:
    """A transcript in which Ana and Ben speak; its address."""
    from server.knowledge.store import sources as sources_store

    src = _speakers.source(org, ns, "Weekly planning", "recording")
    await sources_store.insert_source(src)
    return await _speakers.meeting(
        src,
        "Weekly planning 2026-11-03",
        [("Ana Ruiz", "We ship the export on Friday."), ("Ben Ortiz", "The demo moves.")],
        [SPEAKER, BEN],
    )


async def _erase_for(people: _People, report_id: str) -> tuple[str, dict[str, Any]]:
    """Ana's speaker erasure, started from its preview with the request's `report_id`:
    its id and its status once the saga ended."""
    request = {"namespaces": [people.ns], "identifiers": {"emails": [SPEAKER.email]}}
    answer = await people.admin("erasure.speaker_preview", **request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester=OLGA, report_id=report_id
    )
    erasure_id = str((await people.admin("erasure.request", **body))["erasure_id"])

    async def ended() -> dict[str, Any] | None:
        status = await people.admin("erasure.status", erasure_id=erasure_id)
        return status if status["status"] in ("completed", "failed", "abandoned") else None

    status = await eventually(ended, max_wait=420, interval=2, description="the saga's end")
    assert status["status"] == "completed", status
    return erasure_id, status


async def test_a_speaker_erasure_started_from_a_request_resolves_it_when_its_saga_completes(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    ns = f"rr-{uuid.uuid4().hex[:6]}"
    uri = await _speaker_meeting(org, ns)
    people = _People(control_plane_url, org, ns, mint_test_token)
    report_id = await people.ask(
        {"source_uri": uri}, "my_words", note="I said our ship date.", who=SPEAKER.email
    )

    erasure_id, _status = await _erase_for(people, report_id)
    done = await people.settled(report_id, who=SPEAKER.email)
    assert done["resolution_action"] == {"kind": "speaker_erasure", "ref": erasure_id, "reason": ""}
    assert (done["problem"], done["assignee"]) == (rules.NOTE_REMOVED, OLGA)
    # The saga resolved it once, and a closed request starts no other erasure.
    assert done["version"] == 3
    request = {"namespaces": [ns], "identifiers": {"emails": [SPEAKER.email]}}
    answer = await people.admin("erasure.speaker_preview", **request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester=OLGA, report_id=report_id
    )
    again = await people.post(OLGA, "erasure.request", role="admin", **body)
    assert (again.status_code, _reason(again)) == (422, "report_not_open")


async def test_a_held_meeting_keeps_the_request_taken_until_the_release_finishes_it(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    from server.erasure.app import hold_waits

    ns = f"rr-{uuid.uuid4().hex[:6]}"
    uri = await _speaker_meeting(org, ns)
    people = _People(control_plane_url, org, ns, mint_test_token)
    note = "I said our ship date."
    report_id = await people.ask({"source_uri": uri}, "my_words", note=note, who=SPEAKER.email)
    placed = await people.admin(
        "knowledge.legal_hold.place",
        reason="Matter 2026-14",
        targets=[{"kind": "document", "value": uri}],
    )
    hold_id = placed["hold"]["hold_id"]

    erasure_id, status = await _erase_for(people, report_id)
    assert [w["hold_id"] for w in status["waiting_on_holds"]] == [hold_id]
    waiting = await people.read(SPEAKER.email, report_id)
    assert (waiting["state"], waiting["problem"]) == ("taken", note)
    assert "hold" not in json.dumps(waiting).lower()

    preview = await people.admin("knowledge.legal_hold.release", hold_id=hold_id, dry_run=True)
    await people.admin(
        "knowledge.legal_hold.release",
        hold_id=hold_id,
        confirm=hold_id,
        preview_sha256=preview["would_run"]["preview_sha256"],
    )
    released = await hold_waits.run_released(org, ns)
    assert (released.finished, released.left) == (1, False), released
    done = await people.settled(report_id, who=SPEAKER.email)
    assert done["resolution_action"] == {"kind": "speaker_erasure", "ref": erasure_id, "reason": ""}
    assert done["problem"] == rules.NOTE_REMOVED
