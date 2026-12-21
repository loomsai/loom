"""A worker turn qualifies its source's spec, against ClickHouse and a running server: the
claim asks the turn to qualify while no report is stored for the assigned digest, the
turn's last commit carries the report, and the catalogue shows what it proves and the
mode it admits, the reasons to a namespace admin alone. A report of another spec, or one
sent on a claim that is not the caller's, proves nothing."""

from __future__ import annotations

from typing import Any

from server.knowledge.domain.source_contract import WORDS
from tests.integration.test_source_worker_turn_ch import (
    DIGEST,
    HOME,
    HOST,
    WORKER,
    _assign_notes,
    _assigned,
    _claimed,
    _post,
)

_COMMIT = "knowledge.source.worker.commit"
# The words of `index` for a team's source, and one the server holds for its leak probe.
_PROVEN = ("listing", "list_changes", "removal_evidence", "service_auth", "document_permissions")


def _report(digest: str = DIGEST) -> dict[str, Any]:
    """A live report that proves `_PROVEN` and claims no other word."""
    return {
        "spec_digest": digest,
        "stage": "live",
        "results": [
            {"word": word, "outcome": "proven" if word in _PROVEN else "not_claimed"}
            for word in WORDS
        ],
        "ran_at": "2026-03-10T11:58:00+00:00",
    }


def _card(base: str, token: str, org: str, namespace: str = HOME) -> dict[str, Any]:
    """The capability words and the mode of the source's card as `token` reads them."""
    read = _post(
        base,
        token,
        "knowledge.catalog",
        {
            "org": org,
            "namespace": namespace,
            "sources": ["notes"],
            "fields": ["capabilities", "mode"],
        },
    )
    assert read.status_code == 200, read.text[:300]
    (card,) = read.json()["sources"]
    return dict(card)


def _words(base: str, token: str, org: str, namespace: str = HOME) -> dict[str, dict[str, Any]]:
    """The capability words of the source's card as `token` reads them."""
    return dict(_card(base, token, org, namespace)["capabilities"])


def _ceiling(base: str, token: str, org: str) -> str:
    """The highest rung the source's proven words admit."""
    return str(_card(base, token, org)["mode"]["capability_ceiling"]["name"])


def _ended(base: str, worker: str, org: str, claim: str, **fields: Any) -> dict[str, Any]:
    """The answer to the turn's last commit."""
    at = {"org": org, "namespace": HOME, "name": "notes", "claim": claim, "seq": 1}
    ended = _post(base, worker, _COMMIT, {**at, "done": True, "listing": "complete", **fields})
    assert ended.status_code == 200, ended.text[:300]
    return dict(ended.json())


def test_a_stored_report_proves_its_words_to_the_card(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a claim does not ask the turn to qualify, when the turn's report is not
    stored, when the card does not show its words proven or the mode they admit, when a
    `document_permissions` pass reads as proven, when a viewer is shown a reason, when the
    next claim asks again for the stored digest, when a turn without a report drops the
    stored one, or when the report still proves its words once the source is assigned a
    profile one byte away."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "qualify")
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    viewer = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")
    # With no report the source declares nothing.
    assert not any(state["declared"] for state in _words(base, admin, org).values())
    assert _ceiling(base, admin, org) == "none"

    turn = _claimed(base, worker, org)
    assert "contract_v2" in turn["server_features"]
    assert turn["source"]["qualify"] == {"stage": "live", "reason": "first"}
    assert _ended(base, worker, org, turn["claim"], qualification=_report())["qualification"] == (
        "stored"
    )

    shown = _words(base, admin, org)
    for word in ("listing", "list_changes", "removal_evidence", "service_auth"):
        assert (shown[word]["declared"], shown[word]["proven"], shown[word]["reason"]) == (
            True,
            True,
            "",
        )
        assert shown[word]["proven_at"]
    held = shown["document_permissions"]
    assert (held["declared"], held["proven"], held["reason"]) == (
        True,
        False,
        "failed:leak_probe_pending",
    )
    assert (shown["search"]["declared"], shown["search"]["proven"]) == (False, False)
    assert _ceiling(base, admin, org) == "index"
    seen = _words(base, viewer, org)
    assert seen["listing"]["proven"] and not seen["document_permissions"]["proven"]
    assert {state["reason"] for state in seen.values()} == {""}

    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    assert _post(base, writer, "knowledge.source.sync_now", at).status_code == 200
    following = _claimed(base, worker, org)
    assert "qualify" not in following["source"]
    # A turn that carries no report keeps the stored one.
    assert _ended(base, worker, org, following["claim"])["qualification"] == ""
    assert _words(base, admin, org)["listing"]["proven"]

    # Assigned again on a profile whose digest is one byte away: the stored report judged
    # another spec, so it proves none of its words and the next turn qualifies again.
    changed = DIGEST[:-1] + "c"
    moved = _post(
        base,
        admin,
        "knowledge.source.worker_assign",
        {
            **at,
            "worker_subject": WORKER,
            "reader": "pages",
            "ref": "notes-1",
            "generation": 1,
            "profile_digest": changed,
            "selection": "selected",
            "items": [{"id": "page-1"}, {"id": "page-2"}],
        },
    )
    assert moved.status_code == 200 and moved.json()["changed"], moved.text[:300]
    shown = _words(base, admin, org)
    for word in _PROVEN:
        assert (shown[word]["declared"], shown[word]["proven"], shown[word]["reason"]) == (
            True,
            False,
            "other_digest",
        )
    assert _ceiling(base, admin, org) == "none"
    assert _post(base, writer, "knowledge.source.sync_now", at).status_code == 200
    poll = {"org": org, "readers": ["pages"], "profile_digests": [changed]}
    again = _post(base, worker, "knowledge.source.worker.claim", poll)
    assert again.status_code == 200, again.text[:300]
    assert again.json()["source"]["qualify"] == {"stage": "live", "reason": "first"}


def test_a_report_of_another_spec_or_a_claim_not_the_callers_proves_nothing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a report of another digest is stored or proves a word, when the next
    turn that day is asked again, or when a commit stores its report on a forged claim,
    from the worker subject of another source, or from a token for another namespace
    that holds a source of the same name."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "qualify-other")
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject=HOST)
    # Another agent's home holds a source of the same name, assigned to its own worker.
    elsewhere = "fleet-x"
    _assign_notes(base, mint_test_token, ch_client, org, "sa:fleet:x", elsewhere)
    stranger = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="sa:fleet:x")
    wider = mint_test_token(org=org, namespaces=[HOME, elsewhere], roles=["writer"], subject=WORKER)

    turn = _claimed(base, worker, org)
    last = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"], "seq": 1}
    last |= {"done": True, "qualification": _report()}
    for token, body in (
        (worker, {**last, "claim": "w1.1.forged"}),
        (stranger, last),
        (wider, {**last, "namespace": elsewhere}),
    ):
        refused = _post(base, token, _COMMIT, body)
        assert refused.status_code == 409, refused.text[:300]
        assert refused.json()["detail"]["code"] == "CLAIM_LOST"
    host = mint_test_token(org=org, namespaces=[elsewhere], roles=["admin"], subject=HOST)
    for token, namespace in ((admin, HOME), (host, elsewhere)):
        assert not any(s["declared"] for s in _words(base, token, org, namespace).values())
    other = _report("cd" * 32)
    assert _ended(base, worker, org, turn["claim"], qualification=other)["qualification"] == (
        "other_digest"
    )
    assert not any(state["declared"] for state in _words(base, admin, org).values())
    assert _ceiling(base, admin, org) == "none"
    # The turn sent a report for the digest: the next turn that day is not asked again.
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    at = {"org": org, "namespace": HOME, "name": "notes"}
    assert _post(base, writer, "knowledge.source.sync_now", at).status_code == 200
    assert "qualify" not in _claimed(base, worker, org)["source"]
