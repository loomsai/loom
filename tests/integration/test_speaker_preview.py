"""`erasure.speaker_preview` on the real schema: one namespace holding three Zoom
transcripts with attendee emails (two where the person speaks, one they only attended),
one from a Zoom app without the participants scope, a Meet export and a Slack thread,
and decisions mined from the transcripts. The answer lists exactly the documents and
turns the identifiers reach, the decision that quotes the person and the one that names
them, the title that names them and what could not be checked; the call writes one
audit row, with hashed identifiers, and the preview record of addresses and hashes, and
no other row of the org.

A defect these fail on: a statement the schema refuses, a predicate that drops the Meet
export or the thread from the discussion documents, a turn counted for the wrong
speaker, a decision that quotes someone else listed as quoting, a census of what could
not be checked that counts the wrong documents, a preview that writes another row, and a
record that keeps an identifier or a word.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx

from server.erasure.domain.person_hash import label_hashes, person_hash
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from tests.integration import _lineage, _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import residue, unique_org

EMAIL = "ana.ruiz@acme.test"
SLACK_ID = "U0ANA1234"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
CY = Participant("Cy Park", "cy@acme.test", "zoom-cy")
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
ROLLOUT = "Ana Ruiz owns the rollout plan from here."
INTERVIEW = "I can start with the staging cluster next sprint."
BUDGET = "The budget review is on Thursday."
THREAD = "Yes, it ships on Friday."
_AUDIT = (
    "SELECT namespace, subject FROM loom.audit_log"
    " WHERE org = {org:String} AND event_type = 'erasure.speaker_preview'"
)
_TELEMETRY = (
    "SELECT kind, toJSONString(args) FROM loom.agent_events"
    " WHERE org = {org:String} AND operation = 'erasure.speaker_preview'"
)
_RECORD = (
    "SELECT kind, key, value FROM loom.speaker_erasure_items FINAL"
    " WHERE org = {org:String} AND erasure_id = {id:UUID}"
)


async def _seed(org: str, ns: str) -> dict[str, Any]:
    """The namespace's sources, documents and decisions; the addresses and ids the
    answer names."""
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")
    calls = _speakers.source(org, ns, "Calls", "recording")
    drive = _speakers.source(org, ns, "Team Drive", "gdrive")
    chat = _speakers.source(org, ns, "eng-chat", "slack")
    for src in (weekly, calls, drive):
        await sources_store.insert_source(src)
    # The Zoom app of Calls may not read past meetings' participants.
    await sources_store.write_state(
        org,
        ns,
        calls.name,
        source_id=calls.source_id,
        state_value="ok",
        detail={"participants": {"state": "unavailable", "missing_scope": "participants"}},
    )
    planning = await _speakers.meeting(
        weekly,
        "Weekly planning 2026-11-03",
        [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO), ("Ana Ruiz", "I will tell the customer today.")],
        [ANA, BEN],
    )
    interview = await _speakers.meeting(
        weekly,
        "Interview: Ana Ruiz",
        [("Cy Park", ROLLOUT), ("Ana Ruiz", INTERVIEW)],
        [ANA, CY],
    )
    review = await _speakers.meeting(
        weekly, "Design review 2026-11-05", [("Ben Ortiz", "The cache stays as it is.")], [ANA, BEN]
    )
    customer = await _speakers.meeting(
        calls,
        "Customer call 2026-11-06",
        [("Ana R.", "The contract renews in March."), ("Dee Lang", "Send the draft by Friday.")],
    )
    export = await _speakers.meet_export(
        drive,
        "Planning notes",
        ["Ana Ruiz", "Ben Ortiz"],
        [("Ana Ruiz", BUDGET), ("Ben Ortiz", "Agreed.")],
    )
    launch = await _speakers.thread(
        chat,
        "#launch thread",
        [("Ben Ortiz", "Is the export on track?"), ("Ana Ruiz", THREAD)],
        [Participant("Ana Ruiz", "", SLACK_ID), Participant("Ben Ortiz", "", "U0BEN5678")],
    )
    ship_key, ship_id = await _speakers.mined(
        org,
        ns,
        ns,
        planning,
        scenario="export ship date",
        speaker="Ana Ruiz",
        words=SHIP,
        turn_id=1,
    )
    await _lineage.pin(org, ns, ship_key)
    _, demo_id = await _speakers.mined(
        org, ns, ns, planning, scenario="demo date", speaker="Ben Ortiz", words=DEMO, turn_id=2
    )
    _, rollout_id = await _speakers.mined(
        org,
        ns,
        ns,
        interview,
        scenario="rollout owner",
        speaker="Cy Park",
        words=ROLLOUT,
        turn_id=1,
    )
    return {
        "planning": planning,
        "interview": interview,
        "review": review,
        "customer": customer,
        "export": export,
        "launch": launch,
        "ship": (ship_key, ship_id),
        "demo_id": demo_id,
        "rollout_id": rollout_id,
    }


def _preview(url: str, token: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/erasure.speaker_preview",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=90,
    )
    assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
    return r.json()


def test_a_namespace_preview_lists_exactly_what_the_identifiers_reach_and_writes_one_audit_row(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-preview"), f"eng-{uuid.uuid4().hex[:8]}"
    seeded = run(lambda: _seed(org, ns))
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    body = {
        "org": org,
        "namespaces": [ns],
        "identifiers": {"emails": [EMAIL], "slack_user_ids": [SLACK_ID]},
    }

    before = residue(ch_client, "loom", frozenset({org}))
    answer = _preview(control_plane_url, admin, body)
    # The telemetry row is sent without waiting for its flush: it may land after the
    # audit row.
    wait_until(
        lambda: (
            len(ch_client.query(_AUDIT, parameters={"org": org}).result_rows) >= 1
            and len(ch_client.query(_TELEMETRY, parameters={"org": org}).result_rows) >= 1
        ),
        description="the preview's audit and telemetry rows",
    )
    after = residue(ch_client, "loom", frozenset({org}))
    record = ch_client.query(_RECORD, parameters={"org": org, "id": answer["preview_id"]})
    kinds = sorted(kind for kind, _key, _value in record.result_rows)
    # Beside the audit row, the request's own telemetry row, as every op writes one, and
    # the preview record.
    assert {t: n - before.get(t, 0) for t, n in after.items() if n != before.get(t, 0)} == {
        "audit_log": 1,
        "agent_events": 1,
        "speaker_erasure_items": len(kinds),
    }
    kept = json.dumps(record.result_rows)
    assert "@" not in kept and SLACK_ID not in kept and "Ana" not in kept, kept
    [(kind, args)] = ch_client.query(_TELEMETRY, parameters={"org": org}).result_rows
    assert kind == "request" and "@" not in args and SLACK_ID not in args, args

    [block] = answer["namespaces"]
    assert (answer["leads_with_unchecked"], answer["truncated"]) == (False, False)
    assert answer["unchecked_namespaces"] == []
    docs = {d["source_uri"]: d for d in block["documents"]}
    assert {
        uri: (d["match_basis"], d["turns"], d["participant_only"], d["matched_names"])
        for uri, d in docs.items()
    } == {
        seeded["planning"]: ("email", 2, False, ["Ana Ruiz"]),
        seeded["interview"]: ("email", 1, False, ["Ana Ruiz"]),
        seeded["review"]: ("email", 0, True, ["Ana Ruiz"]),
        seeded["launch"]: ("slack_id", 1, False, ["Ana Ruiz"]),
    }
    for d in docs.values():
        assert d["selected_names"] == d["matched_names"]
        assert len(d["turn_sha256s"]) == d["turns"]
        assert (d["revision"], d["on_hold"], d["deleted"]) == (1, False, False)
    assert docs[seeded["launch"]]["source_name"] == "eng-chat"
    assert docs[seeded["planning"]]["source_name"] == "Weekly planning"

    assert [(u["source_name"], u["reason"], u["documents"]) for u in block["unchecked"]] == [
        ("Calls", "no_participants_stored", 1),
        ("Team Drive", "names_only", 1),
    ]
    assert [
        (s["label"], [(c["name"], c["items"]) for c in s["sources"]])
        for s in block["name_suggestions"]
    ] == [
        ("Ana Ruiz", [("Weekly planning", 3), ("Team Drive", 1), ("eng-chat", 1)]),
        ("Ana R.", [("Calls", 1)]),
    ]
    # Each sample is a turn the label speaks, never the meeting Ana only attended.
    ana, ana_r = (s["sample_turn"] for s in block["name_suggestions"])
    assert ana in {SHIP, INTERVIEW, BUDGET, THREAD}, ana
    assert ana_r == "The contract renews in March."
    assert block["unchecked"][0]["hint"] == (
        "Calls (Zoom): 1 transcript has no participant list because the app lacks the "
        "participants scope. Add the name as it appears in transcripts to search them."
    )

    ship_key, ship_id = seeded["ship"]
    assert block["decisions_quoting"] == [
        {
            "memory_id": ship_id,
            "namespace": ns,
            "memory_key": ship_key,
            "outcome": f"Ana Ruiz: {SHIP}",
            "frozen": True,
            "frozen_by": "pinned",
            "source_uri": seeded["planning"],
        }
    ]
    assert block["decisions_naming"] == [
        {"memory_id": seeded["rollout_id"], "namespace": ns, "outcome": f"Cy Park: {ROLLOUT}"}
    ]
    assert seeded["demo_id"] not in json.dumps(answer)
    assert (block["decisions_outside_scope"], block["mentions"]) == (0, 1)
    # One marker, each document listed, each decision found, and the run hashes of each
    # document that holds a run of the person's words.
    runs = kinds.count("preview_runs")
    assert 0 < runs <= sum(1 for d in docs.values() if d["turns"])
    assert [k for k in kinds if k != "preview_runs"] == sorted(
        ["preview_namespace"]
        + ["preview_doc"] * len(docs)
        + ["preview_derived"] * (len(block["decisions_quoting"]) + len(block["decisions_naming"]))
    )
    rows = {(kind, key): json.loads(value) for kind, key, value in record.result_rows}
    assert list(rows[("preview_namespace", "")]) == ["at"]
    # Each listed document's row holds what the answer lists of it, as hashes.
    assert {k: v for (kind, k), v in rows.items() if kind == "preview_doc"} == {
        uri: {
            "rev": d["revision"],
            "deleted": d["deleted"],
            "held": d["on_hold"],
            "matched": label_hashes(org, d["matched_names"]),
            "turns": [{"hash": h} for h in d["turn_sha256s"]],
        }
        for uri, d in docs.items()
    }
    derived = [v for (kind, _k), v in rows.items() if kind == "preview_derived"]
    assert sorted((v["basis"], v["state"], v["namespace"]) for v in derived) == [
        ("names", "listed", ns),
        ("quotes", "listed", ns),
    ]
    assert all(set(v["source_keys"]) <= set(docs) for v in derived)
    assert any(seeded["planning"] in v["source_keys"] for v in derived if v["basis"] == "quotes")
    assert [(t["source_uri"], t["title"], t["can_retitle"]) for t in block["titles_naming"]] == [
        (seeded["interview"], "Interview: Ana Ruiz", True)
    ]
    assert block["titles_naming"][0]["decisions_citing"] == 1
    assert block["held"] == [] and block["changes"] == []

    [(namespace, subject)] = ch_client.query(_AUDIT, parameters={"org": org}).result_rows
    assert namespace == ns
    assert json.loads(subject) == {
        "namespaces": [ns],
        "identifiers": {"emails": 1, "slack_user_ids": 1, "speaker_names": 0, "upstream_ids": 0},
        "person_sha256": sorted(
            [person_hash(org, "email", EMAIL), person_hash(org, "slack_id", SLACK_ID)]
        ),
        "documents": 4,
        "preview_sha256": answer["preview_sha256"],
    }
    assert "@" not in subject and "Ana" not in subject and SLACK_ID not in subject

    # The same call answers the same hash; a document left out changes it and is named.
    again = _preview(control_plane_url, admin, body)
    assert again["preview_sha256"] == answer["preview_sha256"]
    narrowed = _preview(
        control_plane_url,
        admin,
        {
            **body,
            "selection": {ns: {seeded["launch"]: []}},
            "earlier": {ns: {uri: d["turn_sha256s"] for uri, d in docs.items()}},
        },
    )
    [left] = [
        d for d in narrowed["namespaces"][0]["documents"] if d["source_uri"] == seeded["launch"]
    ]
    assert (left["selected_names"], left["turns"]) == ([], 0)
    assert narrowed["preview_sha256"] != answer["preview_sha256"]
