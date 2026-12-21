"""A speaker erasure on the real schema: a namespace holding two Zoom transcripts in which
one person speaks, one of them titled with their name, and a third the person attended
without a word. The request built from the preview erases the person's turns from the
current text and from every earlier row of each document, removes their participant
entry, gives the title that names them a neutral one, keeps everyone else's turns, and a
meeting written after it stores none of the person's turns. The ledger and the list name
the person by counts and hashes only. A meeting on legal hold keeps the person's turns,
every row of it, until the hold is released, after which the release leg erases them; and
a decision quoting the person is purged, its quoting edges included.

A defect these fail on: a rewrite that drops another speaker's turn, a purge that leaves
a row below the rewritten head, a silent attendee left listed, a title left naming the
person, a later write the suppression entry does not reach, a clear email in the ledger
or the list, a held meeting rewritten or left whole after its release, and a decision or
an edge holding the person's words left behind.

CI runs the file under either memory authority (the ClickHouse parts and
`integration-postgres`). The release leg runs in this process (`hold_waits.run_released`),
on this test's namespace only. Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.speaker_text import PLACEHOLDER
from server.knowledge.store import sources as sources_store
from tests.integration import _lineage, _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
STAGING = "I can start with the staging cluster next sprint."
LATER = "The rollout notes go out with the release on Tuesday."
_ROWS = (
    "SELECT title, content FROM loom.documents"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_HEAD = (
    "SELECT content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_PARTICIPANTS = (
    "SELECT participants FROM loom.discussion_turns"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_SUPPRESSED = (
    "SELECT count() FROM loom.audit_log"
    " WHERE org = {org:String} AND event_type = 'speaker.suppressed'"
)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _rows(ch: Any, org: str, ns: str, uri: str) -> list[tuple[str, str]]:
    return list(ch.query(_ROWS, parameters={"org": org, "ns": ns, "uri": uri}).result_rows)


def _finished(url: str, token: str, org: str, erasure_id: str) -> dict[str, Any]:
    """The saga's status once it ended."""
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(_post(url, token, "erasure.status", {"org": org, "erasure_id": erasure_id}))
        return status.get("status") in ("completed", "failed", "abandoned")

    # The census waits for writes that read the entries before the suppression step.
    wait_until(done, max_wait=420, interval=2, description="the speaker saga's end")
    return status


def _erase_ana(url: str, token: str, org: str, ns: str) -> dict[str, Any]:
    """Ana's speaker erasure in `ns`, requested from its preview: the status at its end."""
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _post(url, token, "erasure.speaker_preview", request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-2"
    )
    started = _post(url, token, "erasure.request", {"org": org, **body})
    status = _finished(url, token, org, started["erasure_id"])
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    return status


def test_a_speaker_erasure_removes_the_persons_turns_and_keeps_them_out_later(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-erasure"), f"eng-{uuid.uuid4().hex[:8]}"
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> tuple[str, str, str]:
        await sources_store.insert_source(weekly)
        planning = await _speakers.meeting(
            weekly,
            "Weekly planning 2026-11-03",
            [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)],
            [ANA, BEN],
        )
        interview = await _speakers.meeting(
            weekly, "Interview: Ana Ruiz", [("Ben Ortiz", DEMO), ("Ana Ruiz", STAGING)], [ANA, BEN]
        )
        standup = await _speakers.meeting(
            weekly, "Standup 2026-11-04", [("Ben Ortiz", DEMO)], [ANA, BEN]
        )
        return planning, interview, standup

    planning, interview, standup = run(seed)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    answer = _post(control_plane_url, admin, "erasure.speaker_preview", request)
    [found] = answer["namespaces"]
    assert {d["source_uri"]: d["participant_only"] for d in found["documents"]} == {
        planning: False,
        interview: False,
        standup: True,
    }
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-1"
    )
    started = _post(control_plane_url, admin, "erasure.request", {"org": org, **body})
    erasure_id = started["erasure_id"]
    status = _finished(control_plane_url, admin, org, erasure_id)
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert status["reference"] == "T-1"
    assert (status["documents_rewritten"], status["turns_removed"]) == (3, 2)
    assert status["titles_rewritten"] == 1
    assert EMAIL not in json.dumps(status)

    # No row below the rewritten head is left, and the head keeps Ben's turn.
    for uri in (planning, interview):
        rows = _rows(ch_client, org, ns, uri)
        assert rows, uri
        for title, content in rows:
            assert SHIP not in content and STAGING not in content, content
            assert PLACEHOLDER in content and DEMO in content, content
            assert "Ana Ruiz" not in title, title
    # The silent attendee's participant entry is gone from every turn map of the meeting.
    params = {"org": org, "ns": ns, "uri": standup}
    maps = ch_client.query(_PARTICIPANTS, parameters=params).result_rows
    assert maps and all(EMAIL not in m for (m,) in maps), maps
    assert all(DEMO in content for _t, content in _rows(ch_client, org, ns, standup))
    assert {t for t, _c in _rows(ch_client, org, ns, interview)} == {
        f"Meeting · {_speakers.START:%Y-%m-%d %H:%M} UTC"
    }

    # A meeting written after the erasure stores none of the person's turns.
    later = run(
        lambda: _speakers.meeting(
            weekly,
            "Weekly planning 2026-11-10",
            [("Ana Ruiz", LATER), ("Ben Ortiz", DEMO)],
            [ANA, BEN],
        )
    )
    [(_title, content)] = _rows(ch_client, org, ns, later)
    assert LATER not in content and DEMO in content and PLACEHOLDER in content
    wait_until(
        lambda: ch_client.query(_SUPPRESSED, parameters={"org": org}).result_rows[0][0] >= 1,
        description="the suppression's audit row",
    )

    # The list finds the saga by the person's email, and names no one.
    listed = _post(control_plane_url, admin, "erasure.list", {"org": org, "person_email": EMAIL})
    rows = listed["rows"]
    assert [r["erasure_id"] for r in rows] == [erasure_id]
    assert rows[0]["reference"] == "T-1"
    assert EMAIL not in json.dumps(rows)


def test_words_kept_out_list_the_entry_and_removing_it_lets_a_resync_write_the_turns(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    """After a speaker erasure the namespace's admin lists its entry with the erasure, the
    reference and the turns a re-sync of a changed meeting dropped, finds it by the
    person's email, and removes it only with the entry id typed again; the next re-sync
    of the changed meeting stores the person's turns."""
    org, ns = unique_org("words-kept-out"), f"eng-{uuid.uuid4().hex[:8]}"
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")
    meeting_id = uuid.uuid4().hex[:10]
    title = "Weekly planning 2026-11-03"

    def head() -> str:
        params = {"org": org, "ns": ns, "uri": uri}
        return str(ch_client.query(_HEAD, parameters=params).result_rows[0][0])

    def sync(lines: list[tuple[str, str]], hours: int) -> str:
        return run(
            lambda: _speakers.meeting(
                weekly,
                title,
                lines,
                [ANA, BEN],
                meeting_id=meeting_id,
                modified=_speakers.START + timedelta(hours=hours),
            )
        )

    async def seed() -> None:
        await sources_store.insert_source(weekly)

    run(seed)
    uri = sync([("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], 0)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    status = _erase_ana(control_plane_url, admin, org, ns)

    # A re-sync of the changed meeting drops Ana's turns and files what it dropped.
    sync([("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO), ("Ana Ruiz", LATER)], 1)
    text = head()
    assert SHIP not in text and LATER not in text and DEMO in text, text
    listed: dict[str, Any] = {}

    def counted() -> bool:
        body = {"org": org, "namespace": ns}
        listed.update(_post(control_plane_url, admin, "erasure.suppressions_list", body))
        return bool(listed["entries"]) and listed["entries"][0]["turns_dropped"] >= 2

    wait_until(counted, description="the entry's dropped turns")
    [entry] = listed["entries"]
    assert (entry["erasure_id"], entry["reference"]) == (status["erasure_id"], "T-2")
    assert entry["documents_dropped"] == 1 and entry["requester"] == status["requester"]
    assert entry["identifiers"]["emails"] == 1
    assert EMAIL not in json.dumps(listed)
    by_email = {"org": org, "namespace": ns, "person_email": EMAIL.upper()}
    found = _post(control_plane_url, admin, "erasure.suppressions_list", by_email)
    assert [e["entry_id"] for e in found["entries"]] == [entry["entry_id"]]
    other = {**by_email, "person_email": "ben@acme.test"}
    assert _post(control_plane_url, admin, "erasure.suppressions_list", other)["entries"] == []

    # Without the typed id nothing changes; with it the entry is removed once.
    remove = {"org": org, "namespace": ns, "entry_id": entry["entry_id"]}
    r = httpx.post(
        f"{control_plane_url}/v1/erasure.suppressions_remove",
        json=remove,
        headers={"Authorization": f"Bearer {admin}"},
        timeout=30,
    )
    assert r.status_code == 422 and r.json()["detail"]["code"] == "CONFIRM_REQUIRED", r.text
    still = _post(
        control_plane_url, admin, "erasure.suppressions_list", {"org": org, "namespace": ns}
    )
    assert [e["entry_id"] for e in still["entries"]] == [entry["entry_id"]]
    confirmed = {**remove, "confirm": entry["entry_id"]}
    done = _post(control_plane_url, admin, "erasure.suppressions_remove", confirmed)
    assert done["removed"] is True and "turns again" in done["returns"]
    after = _post(
        control_plane_url, admin, "erasure.suppressions_list", {"org": org, "namespace": ns}
    )
    assert after["entries"] == []
    again = _post(control_plane_url, admin, "erasure.suppressions_remove", confirmed)
    assert again["removed"] is False

    # The next re-sync of the changed meeting stores Ana's turns again.
    sync([("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO), ("Ana Ruiz", STAGING)], 2)
    text = head()
    assert SHIP in text and STAGING in text and DEMO in text, text


@pytest.mark.slow
def test_a_held_meeting_keeps_the_persons_turns_until_its_hold_is_released(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    from server.erasure.app import hold_waits

    org, ns = unique_org("speaker-held"), f"eng-{uuid.uuid4().hex[:8]}"
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> tuple[str, str]:
        await sources_store.insert_source(weekly)
        held = await _speakers.meeting(
            weekly, "Planning 2026-11-03", [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )
        free = await _speakers.meeting(
            weekly, "Standup 2026-11-04", [("Ana Ruiz", STAGING), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )
        return held, free

    held, free = run(seed)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    hold = {"org": org, "namespace": ns}
    placed = _post(
        control_plane_url,
        admin,
        "knowledge.legal_hold.place",
        {**hold, "reason": "Matter 2026-14", "targets": [{"kind": "document", "value": held}]},
    )
    hold_id = placed["hold"]["hold_id"]

    status = _erase_ana(control_plane_url, admin, org, ns)
    assert status["waiting_on_holds"] == [
        {"hold_id": hold_id, "namespace": ns, "documents": 1, "turns": 1}
    ]
    # The hold keeps every row of its meeting whole; the other meeting loses Ana's turn.
    assert all(SHIP in content for _t, content in _rows(ch_client, org, ns, held))
    assert all(STAGING not in content for _t, content in _rows(ch_client, org, ns, free))

    preview = _post(
        control_plane_url,
        admin,
        "knowledge.legal_hold.release",
        {**hold, "hold_id": hold_id, "dry_run": True},
    )
    digest = preview["would_run"]["preview_sha256"]
    _post(
        control_plane_url,
        admin,
        "knowledge.legal_hold.release",
        {**hold, "hold_id": hold_id, "confirm": hold_id, "preview_sha256": digest},
    )
    released = run(lambda: hold_waits.run_released(org, ns))
    assert (released.finished, released.left) == (1, False), released
    rows = _rows(ch_client, org, ns, held)
    assert rows
    for _title, content in rows:
        assert SHIP not in content and PLACEHOLDER in content and DEMO in content, content
    after = _post(
        control_plane_url, admin, "erasure.status", {"org": org, "erasure_id": status["erasure_id"]}
    )
    assert "waiting_on_holds" not in after, after
    assert run(lambda: hold_waits.run_released(org, ns)).finished == 0


@pytest.mark.slow
def test_a_decision_quoting_the_person_is_purged_with_its_quoting_edges(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-quoted"), f"eng-{uuid.uuid4().hex[:8]}"
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> tuple[str, str]:
        await sources_store.insert_source(weekly)
        planning = await _speakers.meeting(
            weekly, "Planning 2026-11-03", [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)], [ANA, BEN]
        )
        ship, _ = await _speakers.mined(
            org, ns, ns, planning, scenario="export date", speaker="Ana Ruiz", words=SHIP, turn_id=1
        )
        demo, _ = await _speakers.mined(
            org, ns, ns, planning, scenario="demo date", speaker="Ben Ortiz", words=DEMO, turn_id=2
        )
        return ship, demo

    ship, demo = run(seed)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    status = _erase_ana(control_plane_url, admin, org, ns)
    assert status["decisions_purged"] == 1, status

    # No row or edge of Ana's decision is left (an erasure purge deletes its edges, with
    # their quotes); Ben's decision, mined just before the saga started, stays live.
    assert set(run(lambda: _lineage.rows(org, ns))) == {demo}
    edges = run(lambda: _lineage.edges(org, namespace=ns))
    assert [(e["memory_key"], e["state"]) for e in edges] == [(demo, "live")], edges
    assert SHIP not in edges[0]["quotes"] and DEMO in edges[0]["quotes"]
