"""`erasure.speaker_preview` resolving a person's upstream ids on the real schema: one
namespace holding two Slack threads, one whose participant carries the person's email and
Slack member id, one that names the person by the member id alone. Previewed by email
only, the answer lists both threads, the member id with the step that found it and the
name its turns show, and the forms a text may name the person by; the preview record and
the audit row hold no id in clear. An upstream id of a kind no source keys authors by is
refused, naming the kinds. In a repository namespace whose history is read from the code
host, a code-host login lists the change-history rows it wrote, newest first, and none of
another author's.

An org admin with no grant on a restricted namespace previews every namespace: the open
namespace's thread, member id and mirror line are answered, and nothing of the restricted
one is, in any field. A source whose items name their authors by an account no map keys
is one unchecked line.

A member id stored beside the email in one namespace keys the block of another, where a
thread names the person by the id alone; left out as not the person's, it keys none.

A defect these fail on: a stored-id read the schema refuses, a member id the read misses
because the thread's map names no source kind, a block that lists the thread named by the
id alone only when the id is given, a stored id keying only its own namespace, an id left
out keying any, a matched id written to the record in clear, and an upstream id of any
kind accepted, and a change-history read the schema refuses or that lists another
author's rows; a stored id, a mirror or a source of a namespace outside the caller's view
answered, or a mirror line that waits for a mirror the source's registry row never names;
a source no email can search answered as searched.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.app import person_rows
from server.code.domain.index.repos import RepoConfig
from server.code.store.index import CodeRepo
from server.code.store.index.rows import build_row, pr_history_row
from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
from server.erasure.app.speaker_preview import speaker_preview
from server.erasure.domain.person_hash import person_hash
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources
from server.operations.base import Role
from tests.integration import _in_process, _mirrored_copy, _speakers
from tests.integration._eventually import wait_until
from tests.integration._in_process import run
from tests.integration._resources import grant_rows, register_rows, unique_org

EMAIL = "ana.ruiz@acme.test"
SLACK_ID = "U0ANA4321"
_AUDIT = (
    "SELECT subject FROM loom.audit_log"
    " WHERE org = {org:String} AND event_type = 'erasure.speaker_preview'"
)
_RECORD = (
    "SELECT kind, key, value FROM loom.speaker_erasure_items FINAL"
    " WHERE org = {org:String} AND erasure_id = {id:UUID}"
)


async def _seed(org: str, ns: str) -> tuple[str, str]:
    """Two threads of one chat source: the first names the person by email and member id,
    the second by the member id alone; their addresses."""
    chat = _speakers.source(org, ns, "eng-chat", "slack")
    ben = Participant("Ben Ortiz", "ben@acme.test", "U0BEN8765")
    by_email = await _speakers.thread(
        chat,
        "#launch thread",
        [("Ben Ortiz", "Is the export on track?"), ("Ana Ruiz", "Yes, it ships on Friday.")],
        [Participant("Ana Ruiz", EMAIL, SLACK_ID), ben],
    )
    by_id = await _speakers.thread(
        chat,
        "#ops thread",
        [("Ana Ruiz", "The deploy window moves to Tuesday."), ("Ben Ortiz", "Noted.")],
        [Participant("Ana Ruiz", "", SLACK_ID), ben],
    )
    return by_email, by_id


async def _by_id_only(org: str, ns: str) -> str:
    """A chat source whose one thread names the person by the member id alone; its
    address."""
    chat = _speakers.source(org, ns, "ops-chat", "slack")
    return await _speakers.thread(
        chat,
        "#ops thread",
        [("Ana Ruiz", "The rollback plan is in the doc.")],
        [Participant("Ana Ruiz", "", SLACK_ID)],
    )


def _post(url: str, token: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/erasure.speaker_preview",
        json=body,
        headers={"Authorization": f"Bearer {token}"},
        timeout=90,
    )


def test_an_email_finds_the_member_id_stored_beside_it_and_the_thread_naming_only_the_id(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("speaker-ids"), f"eng-{uuid.uuid4().hex[:8]}"
    by_email, by_id = run(lambda: _seed(org, ns))
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")

    r = _post(
        control_plane_url,
        admin,
        {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}},
    )
    assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
    answer = r.json()

    [block] = answer["namespaces"]
    assert {d["source_uri"]: (d["match_basis"], d["turns"]) for d in block["documents"]} == {
        by_email: ("email", 1),
        by_id: ("slack_id", 1),
    }
    assert block["matched_ids"] == [
        {
            "kind": "slack",
            "id": SLACK_ID,
            "id_sha256": person_hash(org, "uid", f"slack:{SLACK_ID}"),
            "step": "email",
            "display_names": ["Ana Ruiz"],
            "current_name": "",
            "no_display_name": False,
        }
    ]
    assert (block["code_rows"], block["code_rows_more"], block["mirrors"]) == ([], 0, [])
    assert answer["search_forms"] == [EMAIL, "@Ana Ruiz", f"@{SLACK_ID}", f"<@{SLACK_ID}>"]

    wait_until(
        lambda: len(ch_client.query(_AUDIT, parameters={"org": org}).result_rows) >= 1,
        description="the preview's audit row",
    )
    [(subject,)] = ch_client.query(_AUDIT, parameters={"org": org}).result_rows
    record = ch_client.query(_RECORD, parameters={"org": org, "id": answer["preview_id"]})
    kept = json.dumps([subject, record.result_rows], default=str)
    assert record.result_rows and SLACK_ID not in kept and "@" not in kept, kept


def test_a_member_id_stored_in_one_namespace_keys_the_other_and_one_left_out_keys_none(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """An erasure built from the answer keys every namespace by the member ids it names, so
    the preview keys every block by them: the thread naming the person by the id alone, in
    a namespace whose maps never store the id beside the email, is listed. Left out as not
    the person's, the id keys no block and is answered in none."""
    org = unique_org("speaker-ids")
    eng, ops = f"eng-{uuid.uuid4().hex[:8]}", f"ops-{uuid.uuid4().hex[:8]}"
    by_email, _ = run(lambda: _seed(org, eng))
    in_ops = run(lambda: _by_id_only(org, ops))
    # Previewing several namespaces takes an org admin signed in itself.
    admin = _person_token(
        mint_test_token, org, [eng, ops], ["org_admin", "admin"], "boss@acme.test"
    )

    def preview(**identifiers: list[str]) -> dict[str, dict[str, Any]]:
        body = {"org": org, "namespaces": [eng, ops], "identifiers": identifiers}
        r = _post(control_plane_url, admin, body)
        assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
        return {b["namespace"]: b for b in r.json()["namespaces"]}

    found = preview(emails=[EMAIL])
    assert [(d["source_uri"], d["match_basis"]) for d in found[ops]["documents"]] == [
        (in_ops, "slack_id")
    ]
    assert {ns: [(m["id"], m["step"]) for m in b["matched_ids"]] for ns, b in found.items()} == {
        eng: [(SLACK_ID, "email")],
        ops: [(SLACK_ID, "email")],
    }

    left = preview(emails=[EMAIL], left_out_slack_user_ids=[SLACK_ID])
    assert {ns: [d["source_uri"] for d in b["documents"]] for ns, b in left.items()} == {
        eng: [by_email],
        ops: [],
    }
    assert [m for b in left.values() for m in b["matched_ids"]] == []


def test_an_upstream_id_of_a_kind_no_source_keys_by_id_is_refused_naming_the_kinds(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns = unique_org("speaker-ids"), f"eng-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")

    for given, named in (("tracker:ana", "github"), (f"slack:{SLACK_ID}", "slack_user_ids")):
        r = _post(
            control_plane_url,
            admin,
            {"org": org, "namespaces": [ns], "identifiers": {"upstream_ids": [given]}},
        )
        assert r.status_code == 422 and named in r.text, f"{r.status_code} {r.text[:500]}"


async def _history(org: str, ns: str) -> None:
    """A merged change and an issue by the person's login, a merged change by another."""
    merged = datetime(2026, 11, 3, 10, tzinfo=UTC)
    await CodeRepo().insert_rows(
        "code_pr_history",
        [
            pr_history_row(
                org=org,
                namespace=ns,
                pr_number=number,
                title="Change",
                body_excerpt="",
                author=author,
                files=["src/app.py"],
                merged_at=merged.replace(day=day),
            )
            for number, author, day in ((41, "Octo-Ana", 3), (42, "ben", 4))
        ],
    )
    await CodeRepo().insert_rows(
        "code_gh_items",
        [
            build_row(
                "code_gh_items",
                org=org,
                namespace=ns,
                number=12,
                is_pr=False,
                author="octo-ana",
                title="Flaky export",
                opened_at=merged.replace(day=1),
                updated_at=merged.replace(day=1),
            )
        ],
    )


def test_a_login_lists_its_change_history_rows_in_the_repository_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, ns = unique_org("speaker-code"), f"code-{uuid.uuid4().hex[:8]}"
    entry = RepoConfig(
        org=org,
        namespace=ns,
        repo="acme/app",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=("",),
        github_token="",
    )
    # The deployment's repository list: the one entry, its history read from the code host.
    monkeypatch.setattr(person_rows, "configured_repos", lambda: [entry])
    admin = AuthInfo(
        subject="ada", org=org, namespaces=(ns,), roles=(Role.ADMIN,), is_service_account=False
    )
    body = ErasureSpeakerPreviewInput.model_validate(
        {"org": org, "namespaces": [ns], "identifiers": {"upstream_ids": ["github:octo-ana"]}}
    )

    async def preview() -> Any:
        await _history(org, ns)
        set_current_auth(admin)
        try:
            return await speaker_preview(body, caller=admin)
        finally:
            set_current_auth(None)

    [block] = run(preview).namespaces
    # The login as the rows write it, in each spelling they hold.
    assert [(m.kind, m.id, m.step) for m in block.matched_ids] == [
        ("github", "Octo-Ana", "supplied"),
        ("github", "octo-ana", "supplied"),
    ]
    assert [(r.repository, r.number, r.row_kind) for r in block.code_rows] == [
        ("acme/app", 41, "change"),
        ("acme/app", 12, "issue"),
    ]
    assert (block.code_rows_more, block.documents) == (0, [])


def _person_token(
    mint: Callable[..., str], org: str, ns: list[str], roles: list[str], who: str
) -> str:
    return mint(org=org, namespaces=ns, roles=roles, subject=who, is_service_account=False)


async def test_nothing_of_a_namespace_outside_the_view_is_in_any_field(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, tag = unique_org("speaker-view"), uuid.uuid4().hex[:6]
    shown, hidden = f"a-{tag}", f"vault-{tag}"
    vera = f"vera-{tag}@example.com"
    members = {shown: f"UOPEN{tag.upper()}", hidden: f"UVAULT{tag.upper()}"}
    now = datetime.now(UTC).replace(microsecond=0, tzinfo=None)
    uris: dict[str, str] = {}
    mirrors: dict[str, str] = {}
    async with _in_process.stores() as ch:
        # Before the org's first call: the server reads its directory once and keeps it.
        await register_rows(
            ch,
            [
                {
                    "org": org,
                    "namespace": hidden,
                    "owner_email": vera,
                    "active": True,
                    "visibility": "private",
                    "classification": "restricted",
                    "created_at": now,
                    "updated_at": now,
                }
            ],
        )
        await grant_rows(
            ch,
            [
                {
                    "org": org,
                    "namespace": hidden,
                    "subject": vera,
                    "role": "admin",
                    "granted_at": now,
                    "granted_by": vera,
                    "revoked_at": None,
                    "version": 1,
                    "status": "active",
                }
            ],
        )
        for ns, member in members.items():
            chat = _speakers.source(org, ns, f"chat-{ns}", "slack")
            uris[ns] = await _speakers.thread(
                chat,
                f"#launch {ns}",
                [("Ana Ruiz", "The export ships on Friday.")],
                [Participant("Ana Ruiz", EMAIL, member)],
            )
            copy = await _mirrored_copy.install(
                org, ns, "The shared plan.", AccessList(owner="ana"), name=f"drive-{ns}"
            )
            mirrors[ns] = copy.mirror

    boss = _person_token(
        mint_test_token, org, ["*"], ["org_admin", "admin", "writer"], f"boss-{tag}@example.com"
    )
    r = _post(
        control_plane_url,
        boss,
        {"org": org, "namespaces": ["*"], "identifiers": {"emails": [EMAIL]}},
    )
    assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
    [block] = r.json()["namespaces"]
    assert block["namespace"] == shown
    assert [d["source_uri"] for d in block["documents"]] == [uris[shown]]
    assert [(m["id"], m["step"]) for m in block["matched_ids"]] == [(members[shown], "email")]
    assert block["mirrors"] == [
        {"code": mirrors[shown], "sources": [f"drive-{shown}"], "retiring": [], "count": None}
    ]
    for secret in (hidden, members[hidden], uris[hidden], mirrors[hidden]):
        assert secret not in r.text, (secret, r.text[:500])

    vault = _person_token(mint_test_token, org, [hidden], ["admin"], vera)
    r = _post(
        control_plane_url,
        vault,
        {"org": org, "namespaces": [hidden], "identifiers": {"emails": [EMAIL]}},
    )
    assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
    [block] = r.json()["namespaces"]
    assert [(m["id"], m["step"]) for m in block["matched_ids"]] == [(members[hidden], "email")]
    assert [m["code"] for m in block["mirrors"]] == [mirrors[hidden]]


async def test_a_source_whose_items_name_authors_by_an_unmatched_account_is_a_line(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns = unique_org("speaker-kinds"), f"eng-{uuid.uuid4().hex[:8]}"
    async with _in_process.stores():
        await sources.insert_source(
            KnowledgeSource(
                org=org,
                namespace=ns,
                name="Tracker",
                kind="linear",
                source_id=str(uuid.uuid4()),
                created_at=datetime.now(UTC).replace(microsecond=0),
            )
        )
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    r = _post(
        control_plane_url,
        admin,
        {"org": org, "namespaces": [ns], "identifiers": {"emails": [EMAIL]}},
    )
    assert r.status_code == 200, f"{r.status_code} {r.text[:500]}"
    answer = r.json()
    [block] = answer["namespaces"]
    assert [(u["reason"], u["source_name"], u["documents"]) for u in block["unchecked"]] == [
        ("no_author_ids", "Tracker", None)
    ]
    assert answer["leads_with_unchecked"] is True
