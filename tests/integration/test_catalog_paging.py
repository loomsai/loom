"""`knowledge.catalog` paged on the test's own ClickHouse, through the real HTTP and MCP
transports in this process on a server that requires a token, over the catalogue
`tests.fixtures.catalog` seeds: 16 sources, 14 chat sources holding 2,100 channels, 100
of them described, a follow-mode chat source with a channel of its own that follows 500
channels and has one more waiting for its notice, and a mirrored chat source with a
private channel waiting; and 20 pushed sets and a repository set. Read whole, then page
by page under a reply budget, every entry comes once and in order; a chain keeps the
counts its first page read, says when the answer changed, and is bound to its caller and
its filters; the least budget a refusal names serves a page."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

from tests.fixtures.catalog import (
    OWN_CHANNEL,
    PRIVATE_WAITING,
    PUBLIC_WAITING,
    WAITING_FOR,
    add_source,
    catalog_deployment,
    source_rows,
)
from tests.integration._catalog import mcp, post
from tests.integration._catalog import served as served  # the fixture
from tests.integration._resources import unique_org

OP = "knowledge.catalog"
SOURCES, DESCRIBED, ITEMS, PUSHED = 16, 100, 2100, 20
CHATS = SOURCES - 2  # beside the follow-mode source and the mirrored one
FOLLOWED = 500  # the channels the follow-mode source reads, its own channel the first
BUDGET = 6000
# The budget of a chain that checks what its pages read, not how they are cut: fewer
# pages, each still far short of the whole answer.
WIDE = 24_000
PAGES_MAX = 1000  # a chain longer than this never ends


def _token(mint: Any, org: str, ns: str, subject: str = "viewer", role: str = "viewer") -> str:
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


def _entries(answer: dict[str, Any]) -> list[tuple[str, ...]]:
    """A page's entries in the order the answer serves them: each card it serves (not a
    `continued` header), then each waiting channel and item, each line and each pushed
    set."""
    cards = [*answer.get("sources", []), *answer.get("repository_sets", [])]
    out: list[tuple[str, ...]] = [
        ("card", c["type"], c["name"]) for c in cards if not c.get("continued")
    ]
    out += [("pending", c["name"], w["item_key"]) for c in cards for w in c["pending_notice"]]
    out += [("item", c["name"], i["key"]) for c in cards for i in c["items"]]
    out += [("line", line) for line in answer.get("summary", [])]
    out += [("pushed", s["tag"]) for s in answer.get("pushed_sets", [])]
    return out


async def _http_chain(client: Any, bearer: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """Every page of `body` under BUDGET, following `next` to the end."""
    pages: list[dict[str, Any]] = []
    sent = {**body, "reply_chars": BUDGET}
    for _ in range(PAGES_MAX):
        r = await post(client, bearer, sent)
        assert r.status_code == 200, r.text[:500]
        assert len(r.text) <= BUDGET, len(r.text)
        page = r.json()
        pages.append(page)
        if page["next"] is None:
            assert page["cut"] is None and not page["truncated"]
            return pages
        assert page["truncated"] and page["cut"]["next"] == page["next"]
        assert page["cut"]["reason"] == "reply_budget" and page["cut"]["remaining"] > 0
        assert page["next"]["op"] == OP and "org" not in page["next"]["arguments"]
        sent = {"org": body["org"], **page["next"]["arguments"]}
    raise AssertionError("the chain did not end")


async def _mcp_chain(client: Any, bearer: str, body: dict[str, Any]) -> list[dict[str, Any]]:
    """The pages MCP answers on a connection of `?reply_chars=BUDGET`, following each
    page's `next` as the connection names it."""
    pages: list[dict[str, Any]] = []
    tool, arguments = "loom_op", {"op": OP, "arguments": body}
    for _ in range(PAGES_MAX):
        page = await mcp(client, bearer, tool, arguments, f"?reply_chars={BUDGET}")
        pages.append(page)
        nxt = page.get("next")
        if not nxt:
            return pages
        tool, arguments = nxt["tool"], nxt["arguments"]
    raise AssertionError("the chain did not end")


def _served(pages: list[dict[str, Any]]) -> list[tuple[str, ...]]:
    return [e for page in pages for e in _entries(page)]


async def test_the_whole_answer_and_its_pages_hold_every_entry_once(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-pages"), "support"
    world = await catalog_deployment(org, ns)
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns}

    r = await post(served, viewer, body)
    assert r.status_code == 200, r.text[:500]
    whole = r.json()
    assert whole["next"] is None and whole["cut"] is None
    assert whole["coverage"]["legs"] == [{"leg": "catalog", "state": "searched"}]
    entries = _entries(whole)
    cards = [e[2] for e in entries if e[0] == "card"]
    chats = [f"chat-{n:02d}" for n in range(CHATS)]
    assert cards == [*chats, "follow", "private-chat", *world.repositories]
    items = [i for c in whole["sources"] for i in c["items"]]
    assert len(items) == ITEMS + 1
    assert sum(bool(i.get("description")) for i in items) == DESCRIBED
    # The follow-mode source: one card, its own channel, one line, and the waiting one.
    follow = next(c for c in whole["sources"] if c["name"] == "follow")
    assert [i["key"] for i in follow["items"]] == [f"channel:{OWN_CHANNEL}"]
    assert whole["summary"] == [f"{ns}/follow: follows {FOLLOWED - 1} channels"]
    [waiting] = follow["pending_notice"]
    assert (waiting["item_key"], waiting["private"]) == (f"channel:{PUBLIC_WAITING}", False)
    assert waiting["age_s"] >= WAITING_FOR.total_seconds()
    # The mirrored source's waiting channel is private: a viewer sees its card alone.
    private = next(c for c in whole["sources"] if c["name"] == "private-chat")
    assert (private["items"], private["pending_notice"]) == ([], [])
    assert [s["tag"] for s in whole["pushed_sets"]] == world.pushed
    [repo] = whole["repository_sets"]
    assert repo["description"].startswith("The handbook of service 0")

    pages = await _http_chain(served, viewer, body)
    assert len(pages) > 50
    served_entries = _served(pages)
    assert len(served_entries) == len(set(served_entries))
    assert sorted(served_entries) == sorted(entries)
    # The fixed order: cards, waiting, described, other items, lines, pushed sets.
    kinds = [e[0] for e in served_entries]
    assert kinds == sorted(kinds, key=["card", "pending", "item", "line", "pushed"].index)
    assert all(p.get("set_changed") is None for p in pages)

    over_mcp = await _mcp_chain(served, viewer, body)
    assert _served(over_mcp) == served_entries


async def test_one_follow_source_alone_lists_each_channel_it_reads(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-follow"), "support"
    await catalog_deployment(org, ns)
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns, "sources": ["follow"]}
    waiting = f"channel:{PUBLIC_WAITING}"

    r = await post(served, viewer, body)
    assert r.status_code == 200, r.text[:500]
    [card] = r.json()["sources"]
    keys = [i["key"] for i in card["items"]]
    assert len(keys) == FOLLOWED and len(set(keys)) == len(keys)
    assert waiting not in keys and r.json()["summary"] == []
    assert [w["item_key"] for w in card["pending_notice"]] == [waiting]
    assert r.json()["repository_sets"] == r.json()["pushed_sets"] == []

    pages = await _http_chain(served, viewer, body)
    entries = _served(pages)
    assert [e[2] for e in entries if e[0] == "item"] == keys
    assert [e for e in entries if e[0] == "pending"] == [("pending", "follow", waiting)]
    two = await post(served, viewer, {**body, "sources": ["follow", "chat-00"]})
    assert two.json()["summary"] == [f"{ns}/follow: follows {FOLLOWED - 1} channels"]
    # The mirrored source's private waiting channel shows to a namespace admin.
    admin = _token(mint_test_token, org, ns, "admin", role="admin")
    held = (await post(served, admin, {**body, "sources": ["private-chat"]})).json()
    [private] = held["sources"]
    assert [(w["item_key"], w["private"]) for w in private["pending_notice"]] == [
        (f"channel:{PRIVATE_WAITING}", True)
    ]


async def test_a_chain_reads_the_counts_its_first_page_read(
    served: Any, mint_test_token: Any
) -> None:
    """A refresh after the first page counts one of chat-00's channels far past every
    other: the chain keeps the count its first page read, a new read the new one."""
    from server.knowledge.store import catalog as store

    org, ns = unique_org("catalog-pinned"), "support"
    world = await catalog_deployment(org, ns)
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns, "reply_chars": WIDE}
    first = (await post(served, viewer, body)).json()
    assert first["next"] is not None

    later = datetime.now(UTC).replace(microsecond=0)
    chat = world.chats[0]
    ids = [str(i["id"]) for i in chat.items]
    counts = [(c, 100_000 if c == "C0X022" else (i % 23) + 1) for i, c in enumerate(ids)]
    await store.write_stats(source_rows(chat, later, counts))

    pages = [first]
    while pages[-1]["next"] is not None:
        r = await post(served, viewer, {"org": org, **pages[-1]["next"]["arguments"]})
        assert r.status_code == 200, r.text[:500]
        pages.append(r.json())
    assert all(p.get("set_changed") is None for p in pages)
    held = {
        i["key"]: i["documents"]
        for p in pages
        for c in p["sources"]
        if c["name"] == "chat-00"
        for i in c["items"]
    }
    assert held["channel:C0X022"] == 23  # the first page's count

    fresh = (await post(served, viewer, {"org": org, "namespace": ns})).json()
    chat0 = next(c for c in fresh["sources"] if c["name"] == "chat-00")
    undescribed = [i for i in chat0["items"] if not i.get("description")]
    assert (undescribed[0]["key"], undescribed[0]["documents"]) == ("channel:C0X022", 100_000)


async def test_a_page_after_a_source_was_added_says_the_answer_changed(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-changed"), "support"
    await catalog_deployment(org, ns)
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns}
    first = (await post(served, viewer, {**body, "reply_chars": WIDE})).json()
    assert first["next"] is not None and first.get("set_changed") is None

    await add_source(org, ns, "aaa-added", [{"type": "channel", "id": "N1"}])
    pages = [first]
    while pages[-1]["next"] is not None:
        r = await post(served, viewer, {"org": org, **pages[-1]["next"]["arguments"]})
        assert r.status_code == 200, r.text[:500]
        pages.append(r.json())
    assert all(p["set_changed"] is True for p in pages[1:])
    entries = _served(pages)
    assert len(entries) == len(set(entries))
    assert ("card", "source", "aaa-added") not in entries  # it sorts before the cursor


async def test_the_least_budget_a_refusal_names_serves_a_page(
    served: Any, mint_test_token: Any
) -> None:
    """`reply_chars` sent back at the `min_reply_chars` a refusal named serves a page,
    whose `next` carries that `reply_chars`."""
    org, ns = unique_org("catalog-least"), "support"
    await catalog_deployment(
        org,
        ns,
        sources=3,
        described_items=2,
        undescribed_items=4,
        pushed_sets=2,
        follow_channels=0,
        pending=(),
    )
    viewer = _token(mint_test_token, org, ns)
    body = {"org": org, "namespace": ns}
    refused = await post(served, viewer, {**body, "reply_chars": 1})
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert detail["reason"] == "reply_budget_too_small", detail
    least = int(detail["min_reply_chars"])
    page = await post(served, viewer, {**body, "reply_chars": least})
    assert page.status_code == 200, page.text[:300]
    assert len(page.text) <= least
    answer = page.json()
    assert _entries(answer) and answer["next"]["arguments"]["reply_chars"] == least


async def test_a_cursor_serves_only_its_caller_its_filters_and_its_org(
    served: Any, mint_test_token: Any
) -> None:
    org, ns = unique_org("catalog-cursor"), "support"
    await catalog_deployment(org, ns)
    viewer = _token(mint_test_token, org, ns)
    first = (
        await post(served, viewer, {"org": org, "namespace": ns, "reply_chars": BUDGET})
    ).json()
    resume = {"org": org, **first["next"]["arguments"]}

    other = _token(mint_test_token, org, ns, subject="another-viewer")
    refused = await post(served, other, resume)
    assert refused.status_code == 422, refused.text[:300]
    assert refused.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"
    narrowed = await post(served, viewer, {**resume, "include_items": False})
    assert narrowed.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"
    forged = await post(served, viewer, {**resume, "cursor": resume["cursor"][:-6]})
    assert forged.status_code == 422 and forged.json()["detail"]["code"] == "CURSOR_INVALID"

    elsewhere = unique_org("catalog-cursor")
    theirs = _token(mint_test_token, elsewhere, ns)
    replayed = await post(served, theirs, {**resume, "org": elsewhere})
    assert replayed.status_code == 422, replayed.text[:300]
    assert replayed.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED"

    # A viewer of another namespace naming this one is answered as for one nobody has.
    stranger = _token(mint_test_token, org, "elsewhere")
    named = await post(served, stranger, resume)
    absent = f"nobody-{uuid.uuid4().hex[:6]}"
    nobody = await post(served, stranger, {**resume, "namespace": absent})
    assert named.status_code == nobody.status_code != 200, named.text[:300]
    assert named.text.replace(ns, absent) == nobody.text and "chat-00" not in named.text
