"""`knowledge.catalog`'s document sets and waiting channels on the test's own ClickHouse,
through the real HTTP transport in this process on a server that requires a token: the
sets pushed to a namespace and its repository sets, counted in the background after the
namespace's first read, of the documents every reader of it may read; and the channels
waiting for their notice, as each reader may see them, until a confirmation and the
next refresh."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from tests.fixtures.catalog import WAITING_FOR, private_waiting
from tests.integration._catalog import counted, post
from tests.integration._catalog import served as served  # the fixture
from tests.integration._mirrored_copy import document
from tests.integration._resources import unique_org

PUSHED_DOCUMENTS = 1000
BATCH = 500  # knowledge.bulk_add's bound
REPO = "0a1b2c3d4e"  # a repository's 10-hex id


def _token(mint: Any, org: str, ns: str, role: str, subject: str) -> str:
    """A person's token, as a namespace admin reads the channels of its sources."""
    return str(
        mint(
            org=org,
            namespaces=[ns],
            roles=[role],
            subject=f"{subject}@example.com",
            is_service_account=False,
            session_id=str(uuid.uuid4()),
        )
    )


def _legs(answer: dict[str, Any]) -> list[dict[str, Any]]:
    return list(answer["coverage"]["legs"])


async def test_a_pushed_set_counts_the_documents_every_reader_may_read(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-pushed"), "archive"
    writer = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    for part in range(PUSHED_DOCUMENTS // BATCH):
        entries = [
            {
                "source_uri": f"https://example.com/chat/{part}/{i}",
                "content": f"Thread {part}-{i} of the release channel.",
                "tags": ["archive:chat"],
            }
            for i in range(BATCH)
        ]
        r = await served.post(
            "/v1/knowledge.bulk_add",
            json={"org": org, "namespace": ns, "entries": entries},
            headers={"Authorization": f"Bearer {writer}"},
            timeout=300.0,
        )
        assert r.status_code == 200, r.text[:500]
    # One person's own document, tagged as the set: counted in none.
    await document(
        org,
        ns,
        "https://example.com/chat/mine",
        "A note one person keeps.",
        title="Mine",
        tags=("archive:chat", "archive:mine"),
        user_id="person-1",
    )
    viewer = _token(mint_test_token, org, ns, "viewer", "viewer")
    body = {"org": org, "namespace": ns}

    first = (await post(served, viewer, body)).json()
    assert _legs(first) == [
        {"leg": "catalog", "state": "partial", "reason": "sets_pending", "namespaces": [ns]}
    ]
    assert first["pushed_sets"] == []

    answer = await counted(lambda: post(served, viewer, body))
    assert _legs(answer) == [{"leg": "catalog", "state": "searched"}]
    [pushed] = answer["pushed_sets"]
    assert (pushed["namespace"], pushed["tag"], pushed["documents"]) == (
        ns,
        "archive:chat",
        PUSHED_DOCUMENTS,
    )
    assert pushed["newest_at"].endswith(("Z", "+00:00"))
    assert answer["repository_sets"] == [] and answer["summary"] == []
    # A request that names a kind or a source lists no pushed set.
    for narrowed in ({"kinds": ["slack"]}, {"sources": ["chat"]}):
        r = await post(served, viewer, {**body, **narrowed})
        assert r.status_code == 200, r.text[:500]
        assert r.json()["pushed_sets"] == [] and r.json()["repository_sets"] == []


async def test_a_repository_set_lists_its_documents_and_its_card(
    served: Any, mint_test_token: Any
) -> None:
    from server.code.domain.index.repo_documents import KIND_TAG, address
    from server.knowledge.app import catalog_admin
    from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR

    org, ns = unique_org("catalog-repo"), "eng"
    for path in ("README.md", "docs/setup.md", "docs/deploy.md"):
        await document(
            org,
            ns,
            address(REPO, path),
            f"# {path}\n\nHow the service is built.",
            title=path,
            tags=(f"repo:{REPO}", KIND_TAG),
            actor=REPO_DOCUMENTS_ACTOR,
        )
    described = "The service's handbook: setup and deploys."
    await catalog_admin.repository_card(org, ns, REPO, {"description": described}, origins=())
    viewer = _token(mint_test_token, org, ns, "viewer", "viewer")
    body = {"org": org, "namespace": ns}

    answer = await counted(lambda: post(served, viewer, body))
    [card] = answer["repository_sets"]
    assert (card["type"], card["name"], card["namespace"], card["kind"]) == (
        "repository_set",
        f"repo:{REPO}",
        ns,
        "repository",
    )
    assert (card["documents"], card["description"]) == (3, described)
    assert answer["pushed_sets"] == [] and answer["sources"] == []

    only = await post(served, viewer, {**body, "kinds": ["repository"]})
    assert only.status_code == 200, only.text[:500]
    assert [c["name"] for c in only.json()["repository_sets"]] == [f"repo:{REPO}"]
    assert only.json()["pushed_sets"] == []


async def _public_follow(org: str, ns: str, waiting: str, since: datetime) -> Any:
    """A chat source of the namespace that follows channels by name, its sync state as a
    turn leaves it when channel `waiting` began to wait for its notice, and its catalogue
    rows refreshed a refresh period ago."""
    from server.knowledge.app import catalog_stats
    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources

    src = KnowledgeSource(
        org=org,
        namespace=ns,
        name="chat",
        kind="slack",
        source_id=str(uuid.uuid4()),
        items=[{"type": "follow", "include": ["eng-*"], "exclude": []}],
        created_at=since.replace(microsecond=0),
        active=True,
    )
    await sources.insert_source(src)
    entry = {"name": "eng-public", "follow": "pending_notice", "pending_since": since.isoformat()}
    await sources.write_state(
        org,
        ns,
        src.name,
        source_id=src.source_id,
        state_value="",
        detail={"slack_channels": {waiting: entry}},
    )
    earlier = datetime.now(UTC) - timedelta(seconds=catalog_stats.REFRESH_AFTER_S + 5)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(catalog_stats, "utc_now", lambda: earlier)
        assert await catalog_stats.refresh(src) > 0
    return src


def _waiting(answer: dict[str, Any]) -> dict[str, list[str]]:
    """{source: the item keys of its channels waiting for their notice}."""
    return {c["name"]: [w["item_key"] for w in c["pending_notice"]] for c in answer["sources"]}


async def test_a_waiting_channel_shows_to_whom_it_may_until_it_is_confirmed(
    served: Any, mint_test_token: Any
) -> None:
    from server.knowledge.app import catalog_stats

    org, ns = unique_org("catalog-waiting"), "support"
    now = datetime.now(UTC).replace(microsecond=0)
    since = now - timedelta(hours=2)
    src = await _public_follow(org, ns, "C0PUBLIC1", since)
    await private_waiting(org, ns, "C0PRIVATE", now - timedelta(minutes=1))
    viewer = _token(mint_test_token, org, ns, "viewer", "viewer")
    admin = _token(mint_test_token, org, ns, "admin", "admin")
    body = {"org": org, "namespace": ns, "sources": ["chat", "private-chat"]}

    seen = (await post(served, viewer, body)).json()
    assert _waiting(seen) == {"chat": ["channel:C0PUBLIC1"], "private-chat": []}
    [public] = next(c for c in seen["sources"] if c["name"] == "chat")["pending_notice"]
    assert (public["name"], public["private"]) == ("eng-public", False)
    assert public["age_s"] >= 2 * 3600 and public["pending_since"].endswith(("Z", "+00:00"))
    assert "C0PRIVATE" not in str(seen) and "c0private" not in str(seen)

    held = (await post(served, admin, body)).json()
    assert _waiting(held) == {"chat": ["channel:C0PUBLIC1"], "private-chat": ["channel:C0PRIVATE"]}
    [private] = next(c for c in held["sources"] if c["name"] == "private-chat")["pending_notice"]
    assert (private["name"], private["private"]) == ("c0private", True)
    assert private["age_s"] >= WAITING_FOR.total_seconds()

    confirm = {
        "org": org,
        "namespace": ns,
        "name": "chat",
        "confirm_channels": ["C0PUBLIC1"],
        "members_notified": True,
    }
    r = await served.post(
        "/v1/knowledge.source.update",
        json=confirm,
        headers={"Authorization": f"Bearer {admin}"},
        timeout=60.0,
    )
    assert r.status_code == 200, r.text[:500]
    assert r.json()["confirmed"] == ["C0PUBLIC1"]
    assert await catalog_stats.refresh(src) > 0

    after = (await post(served, viewer, {**body, "sources": ["chat"]})).json()
    [card] = after["sources"]
    assert card["pending_notice"] == []
    assert [i["key"] for i in card["items"]] == ["channel:C0PUBLIC1"]
