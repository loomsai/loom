"""Keep-out entries on the real schema: an entry holding a person's Slack member id as an
upstream id keeps their turns out of a re-synced thread, counted on the entry with the
reason `excluded: person`, and once removed the next sync writes them; a GitHub login an
entry holds is written into the change history without its text; and a namespace at
`erasure_keep_out_max_entries` refuses a speaker erasure until the setting is raised.

Entries are written in this process with `speaker_suppressions.insert_entry`, as a later
release's erasure writes them; this release reads the columns and writes none.

A defect these fail on: an upstream id that matches no turn, an audit row that names the
person or no source, a removed entry still applied, a kept-out change stored with its
text, and a full namespace that accepts the erasure or names no setting to raise.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from loom.erasure import speaker_request_from_preview

from server.erasure.app import speaker_entries
from server.erasure.domain.person_hash import person_hash
from server.erasure.store import speaker_suppressions
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import slack
from server.knowledge.domain.speaker_text import PLACEHOLDER
from tests.integration import _speakers
from tests.integration._eventually import overrides_adopted_sync, wait_until
from tests.integration._in_process import run
from tests.integration._resources import unique_org

SETTING = "erasure_keep_out_max_entries"
TEAM, CHANNEL = "T0ACME", "C0LAUNCH"
ANA, BEN = "U0ANA1", "U0BEN2"
PEOPLE = {ANA: slack.Person(ANA, "Ana Lima"), BEN: slack.Person(BEN, "Ben Ode")}
SHIP = "We ship the export on Friday after the review."
DEMO = "Then the demo moves to Monday morning."
LATER = "The rollout notes go out with the release on Tuesday."
_HEAD = (
    "SELECT content FROM loom.documents FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
)
_SUPPRESSED = (
    "SELECT subject FROM loom.audit_log"
    " WHERE org = {org:String} AND event_type = 'speaker.suppressed'"
)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=90
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
    return r.json()


async def _entry(org: str, ns: str, *, uids: list[str]) -> str:
    """An active entry of one erasure in `ns` that names the person by upstream ids
    alone; its id."""
    erasure_id = str(uuid.uuid4())
    entry_id = speaker_entries.entry_id_of(erasure_id, ns)
    await speaker_suppressions.insert_entry(
        org,
        ns,
        entry_id=entry_id,
        erasure_id=erasure_id,
        reference="T-7",
        emails=[],
        slack_ids=[],
        names=[],
        title_tokens=[],
        retitled=[],
        kept_titles=[],
        selected={},
        decision_reach=[ns],
        include_naming_decisions=False,
        retitle_later=False,
        counts={"emails": 0, "slack_user_ids": 0, "speaker_names": 0},
        uids=uids,
    )
    return entry_id


def _message(at: datetime, user: str, text: str, thread: str) -> dict[str, Any]:
    return {
        "type": "message",
        "ts": slack.ts_of(at),
        "thread_ts": thread,
        "user": user,
        "text": text,
    }


def test_an_upstream_id_keeps_the_persons_turns_out_until_the_entry_is_removed(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("keep-out-uid"), f"eng-{uuid.uuid4().hex[:8]}"
    src = _speakers.source(org, ns, "eng-chat", "slack")
    parent_at = datetime(2026, 12, 3, 14, 0, tzinfo=UTC)
    thread = slack.ts_of(parent_at)
    first = [
        _message(parent_at, ANA, SHIP, thread),
        _message(parent_at.replace(minute=5), BEN, DEMO, thread),
    ]

    async def sync(messages: list[dict[str, Any]]) -> str:
        return await _speakers.rendered_thread(
            src, messages, PEOPLE, team=TEAM, channel=CHANNEL, channel_name="launch"
        )

    async def seed() -> tuple[str, str]:
        entry_id = await _entry(org, ns, uids=[person_hash(org, "uid", f"slack:{ANA}")])
        return entry_id, await sync(first)

    entry_id, uri = run(seed)

    def head() -> str:
        params = {"org": org, "ns": ns, "uri": uri}
        return str(ch_client.query(_HEAD, parameters=params).result_rows[0][0])

    text = head()
    assert SHIP not in text and DEMO in text and PLACEHOLDER in text, text
    subjects: list[dict[str, Any]] = []

    def audited() -> bool:
        rows = ch_client.query(_SUPPRESSED, parameters={"org": org}).result_rows
        subjects[:] = [json.loads(s) for (s,) in rows]
        return bool(subjects)

    wait_until(audited, description="the keep-out's audit row")
    [subject] = subjects
    assert subject == {
        "entry_id": entry_id,
        "erasure_id": subject["erasure_id"],
        "address_sha256": address_sha256(uri),
        "turns": 1,
        "comments": 0,
        "source_id": src.source_id,
        "reason": "excluded: person",
    }
    assert ANA not in json.dumps(subjects)

    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    listed = _post(
        control_plane_url, admin, "erasure.suppressions_list", {"org": org, "namespace": ns}
    )
    [entry] = listed["entries"]
    assert entry["entry_id"] == entry_id
    assert (entry["turns_dropped"], entry["comments_dropped"], entry["documents_dropped"]) == (
        1,
        0,
        1,
    )
    assert entry["identifiers"]["upstream_ids"] == 1
    assert person_hash(org, "uid", f"slack:{ANA}") not in json.dumps(listed)

    confirmed = {"org": org, "namespace": ns, "entry_id": entry_id, "confirm": entry_id}
    assert _post(control_plane_url, admin, "erasure.suppressions_remove", confirmed)["removed"]

    # The next sync of the thread, a reply later, stores Ana's turns.
    later = [*first, _message(parent_at.replace(minute=9), ANA, LATER, thread)]
    run(lambda: sync(later))
    text = head()
    assert SHIP in text and LATER in text and DEMO in text, text


def test_a_kept_out_login_is_written_into_the_change_history_without_its_text(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.clients.github import MergedPR
    from server.code.app.run_links import repo_id_of_entry
    from server.code.domain.index.repos import RepoConfig
    from server.code.store.index import CodeRepo
    from server.code.workers import pr_history
    from server.core.datetimes import naive_utc_now

    org = unique_org("keep-out-prs")
    cfg = RepoConfig(
        org=org,
        namespace=f"code-shop-{uuid.uuid4().hex[:6]}",
        repo="acme/shop",
        git_dir="",
        git_remote="https://github.com/acme/shop.git",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
    )
    at = naive_utc_now().replace(microsecond=0)

    def pr(number: int, author: str) -> MergedPR:
        return MergedPR(
            number=number,
            title=f"Retry uploads, by {author}",
            author=author,
            labels=[],
            merge_commit_sha="f" * 40,
            merged_at=at,
            updated_at=at,
            files=["services/upload/retry.py"],
            body=f"The upload client retries with backoff. Written by {author}.",
        )

    async def merged(cfg: Any, since: Any) -> list[MergedPR]:
        return [pr(41, "ana-dev"), pr(42, "ben-ops")]

    monkeypatch.setattr(pr_history, "_merged_prs", merged)

    async def sync() -> tuple[str, bool]:
        entry_id = await _entry(
            org, cfg.namespace, uids=[person_hash(org, "uid", "github:ana-dev")]
        )
        repo = CodeRepo()
        result = pr_history.CodePrHistoryResult()
        keep = pr_history.KeepOut(cfg, pr_history.WORKER_ACTOR)
        return entry_id, await pr_history._sync_repo(cfg, repo, result, keep)

    entry_id, answered = run(sync)
    assert answered is True
    rows = ch_client.query(
        "SELECT pr_number, title, body_excerpt, lexemes, author FROM loom.code_pr_history FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} ORDER BY pr_number",
        parameters={"org": org, "ns": cfg.namespace},
    ).result_rows
    assert rows == [
        (41, "", "", "", "ana-dev"),
        (42, "Retry uploads, by ben-ops", rows[1][2], rows[1][3], "ben-ops"),
    ]
    assert "ben-ops" in rows[1][2]
    [(subject,)] = ch_client.query(_SUPPRESSED, parameters={"org": org}).result_rows
    kept = json.loads(subject)
    assert (kept["entry_id"], kept["kind"], kept["comments"], kept["turns"]) == (
        entry_id,
        "item",
        1,
        0,
    )
    assert kept["address_sha256"] == address_sha256("https://github.com/acme/shop/pull/41")
    assert kept["source_id"] == repo_id_of_entry(cfg)
    assert "ana-dev" not in subject
    # The list counts the change as a comment kept out, in no document.
    admin = mint_test_token(org=org, namespaces=[cfg.namespace], roles=["admin"], subject="ada")
    listed = _post(
        control_plane_url,
        admin,
        "erasure.suppressions_list",
        {"org": org, "namespace": cfg.namespace},
    )
    [entry] = listed["entries"]
    assert (entry["turns_dropped"], entry["comments_dropped"], entry["documents_dropped"]) == (
        0,
        1,
        0,
    )


@pytest.fixture
def bound(control_plane_url: str) -> Iterator[Callable[[int], None]]:
    """Sets `erasure_keep_out_max_entries` for the server; the override is cleared
    afterwards."""
    token = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    with httpx.Client(base_url=control_plane_url, timeout=10.0, headers=headers) as c:

        def set_to(value: int) -> None:
            r = c.post("/v1/admin/settings.set", json={"name": SETTING, "value": value})
            assert r.status_code == 200, r.text
            overrides_adopted_sync()

        try:
            yield set_to
        finally:
            cleared = c.post("/v1/admin/settings.set", json={"name": SETTING, "clear": True})
            if "no override to reset" not in cleared.text:
                assert cleared.status_code == 200, cleared.text
                overrides_adopted_sync()


def test_a_full_namespace_refuses_the_erasure_until_the_setting_is_raised(
    control_plane_url: str,
    mint_test_token: Callable[..., str],
    ch_client: Any,
    bound: Callable[[int], None],
) -> None:
    org, ns = unique_org("keep-out-full"), f"eng-{uuid.uuid4().hex[:8]}"
    columns = ["org", "namespace", "entry_id", "erasure_id", "email_sha256", "slack_id_sha256"]
    columns += ["name_sha256", "title_token_sha256", "state", "version"]
    ch_client.insert(
        speaker_suppressions.TABLE,
        [
            [org, ns, f"sx_{n:012x}", uuid.uuid4(), [], [], [], [], "active", 1]
            for n in range(1_000)
        ],
        column_names=columns,
    )
    bound(1_000)
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    request = {"org": org, "namespaces": [ns], "identifiers": {"emails": ["ana@acme.test"]}}
    answer = _post(control_plane_url, admin, "erasure.speaker_preview", request)
    body = speaker_request_from_preview(
        {"request": request, "answer": answer}, requester="ops@acme.test", reference="T-8"
    )
    r = httpx.post(
        f"{control_plane_url}/v1/erasure.request",
        json={"org": org, **body},
        headers={"Authorization": f"Bearer {admin}"},
        timeout=30,
    )
    assert r.status_code == 409, r.text
    detail = r.json()["detail"]
    assert (detail["reason"], detail["namespace"], detail["setting"]) == (
        "suppressions_full",
        ns,
        SETTING,
    )
    assert "1,000" in detail["message"] and SETTING in detail["message"]

    bound(1_001)
    started = _post(control_plane_url, admin, "erasure.request", {"org": org, **body})
    status: dict[str, Any] = {}

    def done() -> bool:
        body = {"org": org, "erasure_id": started["erasure_id"]}
        status.update(_post(control_plane_url, admin, "erasure.status", body))
        return status.get("status") in ("completed", "failed", "abandoned")

    wait_until(done, max_wait=420, interval=2, description="the speaker saga's end")
    assert status["status"] == "completed", status
