"""A person erasure at a size the request no longer carries, on the real schema.

An org-wide preview over more namespaces with meetings or chats than
`erasure_preview_org_max_namespaces` is refused 422 `preview_org_too_large`, naming and
counting none of them, and served once the setting is raised: the first 500 searched,
the rest unchecked, each once. The CLI then reaches every one of 620 namespaces once:
Preview again (`--from-preview`) keeps the rest unchecked, and `--unchecked-from`
previews them. In one namespace that holds more meetings than a preview lists and more
quoting decisions than one purge batch takes, a confirmation carries the preview's id
and the admin's one edit in a body of a few KB, never a list of every document or turn,
and its saga erases every meeting but the one left out, those past the preview's list
included, and every decision, leaving no residue. A request in an earlier release's
form, with no preview id, answers 409 `preview_stale`.

A defect these fail on: a bound counted before the requester's view, a refusal that names
a namespace, a namespace searched twice or dropped by a follow-up preview, a request body
that grows with the person's documents, a confirmation that trusts a request with no
record, and a saga that stops at the preview's list or at one batch of decisions.

Each case covers more than one page of what it pages, with the server's own bounds. The
namespace holds 50 meetings more than the preview lists, not thousands: that is past the
record's list and past one read of the strong matches (MATCH_PAGE), so the saga pages
both as it would for any larger number. More than 20,000 decisions are left to the unit
tests, which shrink DECISION_BATCH: the write path seeds about ten decisions a second
with eight writers, so 20,000 would take more than half an hour. A namespace left
unchecked for more heads owed to ClickHouse than one read lists is left to
`tests/unit/test_speaker_preview.py`: it needs ClickHouse held behind the Postgres
authority.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.core.background import bounded_gather
from server.erasure.app.speaker_preview import MAX_DECISIONS_LISTED
from server.erasure.app.speaker_saga import DECISION_BATCH, MATCH_PAGE
from server.erasure.domain.scopes import MAX_PREVIEW_DOCUMENTS, MAX_SPEAKER_NAMESPACES
from server.knowledge.domain.discussion import Participant
from server.knowledge.store import sources as sources_store
from server.memory.domain.lineage import Quote
from tests.integration import _lineage, _speakers
from tests.integration._eventually import overrides_adopted_sync, wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

EMAIL = "ana.ruiz@acme.test"
ANA = Participant("Ana Ruiz", EMAIL, "zoom-ana")
BEN = Participant("Ben Ortiz", "ben@acme.test", "zoom-ben")
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
SETTING = "erasure_preview_org_max_namespaces"
FLOOR = 10_000  # the setting's lower bound
SPREAD = 620  # namespaces: past the 500 one preview searches
# past the list and one read of the strong matches, so the saga pages past both
MEETINGS = max(MAX_PREVIEW_DOCUMENTS, MATCH_PAGE) + 50
QUOTING = DECISION_BATCH + 100  # past one purge batch and the decisions a preview lists
SEEDING = 8  # writes at once
MAX_BODY = 1_000_000  # bytes a request body stays under, however many documents
# One bare discussion turn map per namespace: what S0 lists, matching no one.
_BARE_NAMESPACES = """
INSERT INTO loom.discussion_turns
    (org, namespace, source_uri, revision, doc_id, kind, item_type, time_precision, version)
SELECT {org:String}, concat('ns', leftPad(toString(number), 5, '0')),
    concat('zoom://bare/', toString(number)), 1, generateUUIDv4(), 'meeting',
    'meeting_transcript', 'turn', 1
FROM numbers({n:UInt32})
"""
_HEADS = (
    "SELECT source_uri, content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String}"
)


def _call(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=120
    )


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = _call(url, token, op, body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


def _set(url: str, token: str, body: dict[str, Any]) -> None:
    r = _call(url, token, "admin/settings.set", {"name": SETTING, **body})
    assert r.status_code == 200, r.text[:300]
    overrides_adopted_sync()


def _bare(ch_client: Any, org: str, n: int) -> list[str]:
    """`n` namespaces with a turn map that matches no one; their names, in order."""
    ch_client.command(_BARE_NAMESPACES, parameters={"org": org, "n": n})
    return [f"ns{i:05d}" for i in range(n)]


def test_an_org_wide_preview_past_the_setting_is_refused_and_a_raised_one_serves_it(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org = unique_org("speaker-bound")
    count = FLOOR + 1
    everyone = _bare(ch_client, org, count)
    admin = mint_test_token(org=org, roles=["org_admin"], subject="ada", is_service_account=False)
    platform = mint_test_token(org=org, roles=["platform_admin"], subject="root")
    request = {"org": org, "namespaces": ["*"], "identifiers": {"emails": [EMAIL]}}

    _set(control_plane_url, platform, {"value": FLOOR})
    try:
        refused = _call(control_plane_url, admin, "erasure.speaker_preview", request)
        assert refused.status_code == 422, refused.text[:300]
        detail = refused.json()["detail"]
        assert detail["reason"] == "preview_org_too_large", detail
        assert SETTING in refused.text
        assert "ns0" not in refused.text and f"{count:,}" not in refused.text
    finally:
        _set(control_plane_url, platform, {"clear": True})

    answer = _post(control_plane_url, admin, "erasure.speaker_preview", request)
    searched = [b["namespace"] for b in answer["namespaces"]]
    unchecked = answer["unchecked_namespaces"]
    assert len(searched) <= MAX_SPEAKER_NAMESPACES and answer["truncated"]
    assert sorted([*searched, *unchecked]) == everyone


def test_the_cli_previews_every_namespace_once_through_unchecked_from_and_preview_again(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    from loom import cli

    org = unique_org("speaker-spread")
    everyone = _bare(ch_client, org, SPREAD)
    # Ana speaks in one namespace the org-wide preview searches and one past it.
    early, late = everyone[7], everyone[-3]

    async def seed() -> set[str]:
        uris: set[str] = set()
        for ns in (early, late):
            src = _speakers.source(org, ns, "Weekly planning", "recording")
            await sources_store.insert_source(src)
            uris.add(await _speakers.meeting(src, "Weekly planning", [("Ana Ruiz", SHIP)], [ANA]))
        return uris

    meetings = run(seed)
    admin = mint_test_token(org=org, roles=["org_admin"], subject="ada", is_service_account=False)
    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.setenv("LOOM_API_KEY", admin)

    def preview(save: Path, *argv: str | Path) -> dict[str, Any]:
        """`loom erasure speaker preview ARGV --save SAVE`; the file it saved."""
        words = ["erasure", "speaker", "preview", *map(str, argv), "--save", str(save)]
        code = cli.main([*words, "--org", org, "--server", control_plane_url], "loom")
        assert code == 0, capsys.readouterr().err
        saved: dict[str, Any] = json.loads(save.read_text())
        return saved

    def checked(saved: dict[str, Any]) -> list[str]:
        return list(saved["request"]["namespaces"])

    def found(saved: dict[str, Any]) -> set[str]:
        blocks = saved["answer"]["namespaces"]
        return {d["source_uri"] for b in blocks for d in b["documents"]}

    first = preview(tmp_path / "ana.json", "--all-namespaces", "--email", EMAIL)
    left = first["answer"]["unchecked_namespaces"]
    assert len(left) >= SPREAD - MAX_SPEAKER_NAMESPACES
    assert sorted([*checked(first), *left]) == everyone
    # Preview again over the namespaces just checked, a name added: the rest stays unchecked.
    again = preview(
        tmp_path / "ana-again.json",
        "--from-preview",
        tmp_path / "ana.json",
        "--speaker-name",
        "Ana Ruiz",
    )
    assert set(checked(again)) <= set(checked(first))
    assert sorted([*checked(again), *again["answer"]["unchecked_namespaces"]]) == everyone
    # Each later preview takes the next 500 unchecked, until none is left.
    reached, documents = checked(again), found(again)
    saved, path = again, tmp_path / "ana-again.json"
    for n in range(SPREAD):  # bounded: a preview that checks nothing would repeat forever
        if not saved["answer"]["unchecked_namespaces"]:
            break
        saved = preview(nxt := tmp_path / f"ana-{n}.json", "--unchecked-from", path)
        reached += checked(saved)
        documents |= found(saved)
        path = nxt
    assert sorted(reached) == everyone  # every namespace, each once
    assert documents == meetings


async def _quote(org: str, ns: str, uri: str, n: int) -> None:
    """A decision the extractor mined from `uri`, its one quote Ana's turn."""
    scenario = f"ship-{n:05d}"
    citation = f"knowledge:{ns}/{uri}#{scenario}"
    key = await _lineage.record_as_extractor(org, ns, citation, scenario, f"Ana Ruiz: {SHIP}")
    quote = Quote(SHIP, 1, "Ana Ruiz", None, None, None, "")
    await _lineage.record_mined(org, ns, key, ns, uri, scenario, quote)


@pytest.mark.slow
def test_one_confirmation_erases_every_meeting_and_decision_past_the_previews_lists(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-scale"), f"eng-{uuid.uuid4().hex[:8]}"
    weekly = _speakers.source(org, ns, "Weekly planning", "recording")

    async def seed() -> list[str]:
        await sources_store.insert_source(weekly)
        # Addresses in meeting order, so the first is listed and the last are past the list.
        uris = await bounded_gather(
            SEEDING,
            [
                _speakers.meeting(
                    weekly,
                    f"Weekly planning {i:04d}",
                    [("Ana Ruiz", SHIP), ("Ben Ortiz", DEMO)],
                    [ANA, BEN],
                    meeting_id=f"m{i:05d}",
                )
                for i in range(MEETINGS)
            ],
        )
        # None mined from the first meeting, which the admin leaves out.
        quotes = [_quote(org, ns, uris[1 + n % (MEETINGS - 1)], n) for n in range(QUOTING)]
        await bounded_gather(SEEDING, quotes)
        return uris

    uris = run(seed)
    kept = uris[0]
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}}
    # The admin leaves one meeting out and previews again, the choice kept.
    again = _post(
        control_plane_url,
        admin,
        "erasure.speaker_preview",
        {**request, "selection": {ns: {kept: []}}},
    )
    [block] = again["namespaces"]
    assert len(block["documents"]) == MAX_PREVIEW_DOCUMENTS
    assert block["documents_more"] == MEETINGS - MAX_PREVIEW_DOCUMENTS
    assert len(block["decisions_quoting"]) == MAX_DECISIONS_LISTED
    body = speaker_request_from_preview(
        {"request": request, "answer": again}, requester="ops@acme.test", reference="T-9"
    )
    sent = {"org": org, **body}
    assert len(json.dumps(sent).encode()) < MAX_BODY
    scope = json.loads(body["scope_value"])
    assert scope["preview_id"] == again["preview_id"]
    assert scope["selection"] == {ns: {kept: []}}
    assert "preview_turns" not in scope

    # The same request without its preview id: an earlier release's form.
    earlier = {k: v for k, v in scope.items() if k != "preview_id"}
    stale = _call(
        control_plane_url, admin, "erasure.request", {**sent, "scope_value": json.dumps(earlier)}
    )
    assert stale.status_code == 409, stale.text[:300]
    assert stale.json()["detail"]["reason"] == "preview_stale"

    started = _post(control_plane_url, admin, "erasure.request", sent)
    status: dict[str, Any] = {}

    def done() -> bool:
        status.update(
            _post(
                control_plane_url,
                admin,
                "erasure.status",
                {"org": org, "erasure_id": started["erasure_id"]},
            )
        )
        return status.get("status") in ("completed", "failed", "abandoned")

    wait_until(done, max_wait=1200, interval=5, description="the speaker saga's end")
    assert status["status"] == "completed", status
    assert status["residue_count"] == 0, status
    assert status["documents_rewritten"] == MEETINGS - 1, status
    assert status["found_after_preview"] == MEETINGS - MAX_PREVIEW_DOCUMENTS, status
    assert status["decisions_purged"] == QUOTING, status
    heads = dict(ch_client.query(_HEADS, parameters={"org": org, "ns": ns}).result_rows)
    assert len(heads) == MEETINGS
    assert SHIP in heads[kept]
    assert not [uri for uri, text in heads.items() if uri != kept and SHIP in text]
