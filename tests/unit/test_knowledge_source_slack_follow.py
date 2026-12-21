"""A `slack` source's follow item end to end: the add and update that set it, the turn
that resolves it into channels waiting for their notice, the confirmation that starts a
channel's reading, the channels it stops, retires and reads again, and the list and
inspect answers, over the fakes of `test_knowledge_source_sync_slack`."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.errors import LoomServerError, OverloadedError
from server.core.hashing import sha256_text
from server.knowledge.api.models_sources import (
    KnowledgeSourceFollow,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import slack_sources, source_sync_slack
from server.knowledge.app import sources as app
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.sources import SLACK_FOLLOW_MIGRATION, KnowledgeSource
from server.knowledge.store import sources as sources_store
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.slack_fake import refused
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LINK,
    T0,
    _add,
    _added,
    _detail,
    _notice,
    _ran,
    _record,
    _refusal,
    _stored,
    _turn,
    _update,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import (
    _Docs,
    _requests_of,
    _thread,
    _thread_uri,
)
from tests.unit.test_knowledge_source_sync_slack import docs as docs
from tests.unit.test_knowledge_sources import NS, ORG

ENG_API, ENG_WEB, ENG_OLD = "C0000ENG1", "C0000ENG2", "C0000ENG3"
FOLLOW = {"type": "follow", "include": ["eng-*"], "exclude": ["eng-old"]}


def _following(world: _World, **kw: Any) -> KnowledgeSource:
    """A source of the follow item alone, the app in #eng-api, #eng-web and #eng-old
    besides the fixture's channels."""
    world.slack.channel(ENG_API, "eng-api")
    world.slack.channel(ENG_WEB, "eng-web")
    world.slack.channel(ENG_OLD, "eng-old")
    return _added(world, links=None, items=[FOLLOW], members_notified=False, **kw)


def _entries(world: _World) -> dict[str, dict[str, Any]]:
    """The stored channel entries, as `channel_entry` reads them."""
    stored = _detail(world)["slack_channels"]
    return {cid: slack_domain.channel_entry(e) for cid, e in stored.items()}


def _confirm(world: _World, monkeypatch: pytest.MonkeyPatch, *ids: str, **kw: Any) -> Any:
    """`confirm_channels` of `ids`, attested, at the turn clock's now."""
    monkeypatch.setattr(slack_sources, "utc_now", lambda: world.now[0])
    body = _update(confirm_channels=list(ids), members_notified=True, **kw)
    return asyncio.run(app.handle_knowledge_source_update(body))


def _follow(world: _World) -> KnowledgeSourceFollow:
    """The follow block knowledge.source.list answers for the namespace's one source."""
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    follow = listed.sources[0].follow
    assert follow is not None
    return follow


def _past_the_pages(world: _World) -> None:
    """Make the app's channel listing run past FOLLOW_CHANNEL_PAGES, one channel a page."""
    world.slack.page_size = 1
    for n in range(source_sync_slack.FOLLOW_CHANNEL_PAGES):
        world.slack.channel(f"C000000X{n}", f"other-{n}")


def _read(world: _World) -> set[str]:
    """The channels whose history the last turn listed."""
    return {r.url.params["channel"] for r in _requests_of(world, "conversations.history")}


def _reading(world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch) -> str:
    """#eng-api read after its confirmation, one thread of it stored: its address."""
    src = _following(world)
    _turn(world, src, monkeypatch)
    world.advance(3600)
    _confirm(world, monkeypatch, ENG_API)
    ts = _thread(world, ENG_API, world.now[0] - timedelta(hours=2), [world.now[0]])
    world.advance(900)
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    assert docs.written() == [_thread_uri(ENG_API, ts)]
    return _thread_uri(ENG_API, ts)


def test_the_follow_gate_names_its_migration_file() -> None:
    from tests.unit.test_knowledge_source_slack import MIGRATIONS

    names = [p.name for p in MIGRATIONS.glob("*_slack_follow_gate.sql")]
    assert names == [f"{SLACK_FOLLOW_MIGRATION:03d}_slack_follow_gate.sql"]


# ---- the add and the update -----------------------------------------------------------


def test_a_follow_item_alone_is_added_without_the_attestation_and_reads_nothing_yet(
    world: _World,
) -> None:
    src = _following(world)
    assert src.items == [{"type": "follow", "include": ["eng-*"], "exclude": ["eng-old"]}]
    assert world.store.states  # its first turn is asked
    assert _entries(world) == {}


def test_a_follow_item_with_a_channel_asks_the_attestation_for_the_channel(
    world: _World,
) -> None:
    detail = _refusal(app.handle_knowledge_source_add(_add(items=[FOLLOW], members_notified=False)))
    assert (detail["reason"], detail["notice"]) == ("members_not_notified", _notice())
    assert (ORG, NS, "eng-slack") not in world.store.rows


def test_an_add_or_update_with_a_follow_item_waits_for_every_process_to_know_it(
    world: _World,
) -> None:
    world.fleet.update(ready=False, runs=SLACK_FOLLOW_MIGRATION - 1)
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_add(_add(links=None, items=[FOLLOW])))
    assert world.fleet["asked"][-1] == SLACK_FOLLOW_MIGRATION
    world.fleet["ready"] = True
    _added(world)
    world.fleet["ready"] = False
    with pytest.raises(OverloadedError):
        asyncio.run(app.handle_knowledge_source_update(_update(add_items=[FOLLOW])))
    with pytest.raises(OverloadedError):
        asyncio.run(
            app.handle_knowledge_source_update(
                _update(confirm_channels=[ENG_API], members_notified=True)
            )
        )
    read_from = slack_domain.iso_second(T0)
    assert _stored(world).items == [{"type": "channel", "id": DESIGN, "read_from": read_from}]


def test_removing_the_follow_item_opens_no_gate(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a removal of the follow item waits for the follow gate (rolling a fleet
    back below it starts by removing the follow items, on a fleet that no longer reaches
    the gate), or leaves the waiting count behind."""
    world.slack.channel(ENG_API, "eng-api")
    src = _added(world, items=[FOLLOW])
    _turn(world, src, monkeypatch)
    assert _detail(world)["follow_pending_count"] == 1
    world.fleet.update(ready=False, runs=SLACK_FOLLOW_MIGRATION - 1, asked=[])
    asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[{"type": "follow"}])))
    read_from = slack_domain.iso_second(T0)
    assert _stored(world).items == [{"type": "channel", "id": DESIGN, "read_from": read_from}]
    assert SLACK_FOLLOW_MIGRATION not in world.fleet["asked"]
    detail = _detail(world)
    assert (detail["follow_confirmed"], detail["follow_read"]) == ({}, "")
    assert (detail["follow_pending_count"], detail["follow_pending_oldest"]) == (0, {})


def _removed_during_a_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> tuple[dict[str, Any], dict[str, Any]]:
    """The sync state a turn stored with #eng-api waiting for its notice, then the one
    recorded for the next turn, which resolved the follow item before an update removed it
    and ended after the removal."""
    world.slack.channel(ENG_API, "eng-api")
    src = _added(world, items=[FOLLOW])
    _turn(world, src, monkeypatch)
    before = _detail(world)
    read = world.store.states["eng-slack"]
    world.advance(900)
    result = _ran(world, src, monkeypatch)
    asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[{"type": "follow"}])))
    _record(world, src, read, result, monkeypatch)
    return before, _detail(world)


def test_a_turn_that_ends_after_its_follow_item_is_removed_leaves_no_waiting_count(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn writes back the waiting count of a follow item removed while it
    ran: no later turn writes the follow keys, so the source would stay waiting."""
    before, after = _removed_during_a_turn(world, monkeypatch)
    assert before["follow_pending_count"] == 1
    assert (after["status"], after["follow_read"]) == ("ok", "")
    assert (after["follow_pending_count"], after["follow_pending_oldest"]) == (0, {})


def test_the_next_turn_clears_a_waiting_count_an_earlier_build_wrote_back(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An earlier build records a turn that ended after its follow item's removal with the
    turn's keys over the stored ones: fails when the next turn recorded keeps that count."""
    world.slack.channel(ENG_API, "eng-api")
    src = _added(world, items=[FOLLOW])
    result = _ran(world, src, monkeypatch)
    asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[{"type": "follow"}])))
    state = world.store.states["eng-slack"]
    state["detail"] = json.dumps(_detail(world) | result.kind_state)
    assert _detail(world)["follow_pending_count"] == 1
    _turn(world, _stored(world), monkeypatch)
    detail = _detail(world)
    assert (detail["follow_pending_count"], detail["follow_pending_oldest"]) == (0, {})


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_ops_incidents_names_no_source_whose_follow_item_was_removed_during_a_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The notice_waiting read of ops.incidents over the source's stored sync state: fails
    when it names the source once the turn that ended after the removal is recorded."""
    before, after = _removed_during_a_turn(world, monkeypatch)
    src, cutoff = _stored(world), slack_domain.iso_second(world.now[0])
    assert _waiting(src, before, cutoff, tmp_path / "before") == (1, [("eng-slack", ENG_API)])
    assert _waiting(src, after, cutoff, tmp_path / "after") == (0, [])


def _waiting(
    src: KnowledgeSource, detail: dict[str, Any], cutoff: str, path: Path
) -> tuple[int, list[tuple[str, str]]]:
    """How many sources the notice_waiting read names past `cutoff`, and each one's name
    and channel, over ClickHouse holding `src` and its sync state `detail`."""
    ch = KeptCH(
        path,
        ddl("knowledge_sources"),
        ddl("code_index_state"),
        ddl("namespaces"),
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, access, "
        "credential_mode, source_kind, active, version) VALUES "
        f"('{ORG}', '{NS}', '{src.name}', '{src.source_id}', 'namespace', 'shared', 'slack', "
        "true, 1)",
    )
    write = sources_store.write_state(
        ORG, NS, src.name, source_id=src.source_id, state_value="", detail=detail, ch=ch
    )
    asyncio.run(write)
    read = sources_store.notice_waiting_sources(
        ORG, sample=5, cutoff=cutoff, scope="", scope_params={}, ch=ch
    )
    waiting, sample = asyncio.run(read)
    return waiting, [(s["name"], s["channel_id"]) for s in sample]


def test_an_update_sets_replaces_and_removes_the_follow_item(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[FOLLOW])))
    assert _stored(world).items[1] == FOLLOW
    replaced = {"type": "follow", "include": ["ops-*"]}
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[replaced])))
    assert _stored(world).items[1] == {"type": "follow", "include": ["ops-*"], "exclude": []}
    _turn(world, _stored(world), monkeypatch)
    asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[{"type": "follow"}])))
    assert _stored(world).items == src.items
    assert _detail(world)["follow_confirmed"] == {} and _detail(world)["follow_read"] == ""


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (
            {"add_items": [{"type": "follow"}], "remove_items": [{"type": "follow"}]},
            "the follow item both added and removed",
        ),
        ({"remove_items": [{"type": "follow"}]}, "the source holds no follow item"),
        ({"add_items": [{"type": "follow", "include": ["Eng #1"]}]}, "at most 20 patterns"),
        ({"add_items": [{"type": "follow", "include": ["x"] * 21}]}, "at most 20 patterns"),
    ],
)
def test_a_follow_change_that_cannot_apply_is_refused(
    world: _World, change: dict[str, Any], message: str
) -> None:
    _added(world)
    detail = _refusal(app.handle_knowledge_source_update(_update(**change)))
    assert detail["code"] == "BAD_CONFIG" and message in detail["message"]


def test_removing_every_channel_and_the_follow_item_is_refused(world: _World) -> None:
    _following(world)
    detail = _refusal(app.handle_knowledge_source_update(_update(remove_items=[FOLLOW])))
    assert "removes every channel and the follow item" in detail["message"]


# ---- the turn ---------------------------------------------------------------------------


def test_a_followed_channel_waits_for_its_notice_and_nothing_of_it_is_read(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _following(world)
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok"
    assert world.slack.methods() == ["auth.test", "users.conversations"]
    since = slack_domain.iso_second(world.now[0])
    entries = _entries(world)
    assert {cid: e["follow"] for cid, e in entries.items()} == {
        ENG_API: "pending_notice",
        ENG_WEB: "pending_notice",
    }
    assert entries[ENG_API]["pending_since"] == since and entries[ENG_API]["read_from"] == ""
    state = result.kind_state
    assert (state["follow_read"], state["follow_pending_count"]) == ("ok", 2)
    assert state["follow_pending_oldest"] == {"id": ENG_API, "name": "eng-api", "since": since}
    assert "follow_confirmed" not in state and docs.items == []
    assert (_follow(world).pending, _follow(world).oldest_pending_since) == (2, since)


def test_a_confirmed_channel_is_read_from_its_confirmation(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _following(world)
    _turn(world, src, monkeypatch)
    world.advance(3600)
    out = _confirm(world, monkeypatch, ENG_API)
    at = slack_domain.iso_second(world.now[0])
    assert out.confirmed == [ENG_API]
    digest = sha256_text(_notice())
    assert _detail(world)["follow_confirmed"] == {ENG_API: {"at": at, "notice_sha256": digest}}
    # The answers and the stored count count it read before any turn did.
    assert _follow(world).pending == _detail(world)["follow_pending_count"] == 1
    assert _detail(world)["follow_pending_oldest"]["id"] == ENG_WEB
    # The answer shows it read from the confirmation before any turn did.
    shown = {c.id: (c.follow, c.read_from) for c in out.channels}
    assert shown == {ENG_API: ("reading", at), ENG_WEB: ("pending_notice", "")}

    floor = slack_domain.read_floor(at, 30)
    assert floor is not None
    before = _thread(world, ENG_API, floor - timedelta(seconds=1), [floor])
    after = _thread(world, ENG_API, floor + timedelta(seconds=1), [floor + timedelta(hours=1)])
    world.advance(900)
    result = _turn(world, _stored(world), monkeypatch)
    assert result.status == "ok" and _read(world) == {ENG_API}
    oldest = {r.url.params["oldest"] for r in _requests_of(world, "conversations.history")}
    assert slack_domain.ts_of(floor) in oldest
    assert docs.written() == [_thread_uri(ENG_API, after)]
    assert _thread_uri(ENG_API, before) not in docs.written()
    entry = _entries(world)[ENG_API]
    assert (entry["follow"], entry["read_from"], entry["confirmed_at"]) == ("reading", at, at)
    assert entry["notice_sha256"] == digest
    # The turn never writes a confirmation: the stored one stays as the update wrote it.
    assert "follow_confirmed" not in result.kind_state
    assert _detail(world)["follow_confirmed"][ENG_API]["at"] == at
    assert _follow(world).pending == result.kind_state["follow_pending_count"] == 1


def test_a_new_thread_of_a_followed_channel_is_read_at_the_next_turn_unconfirmed_again(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirmed channel needs another confirmation to go on being read: a
    new thread waits one sync interval, as a channel item's does."""
    first = _reading(world, docs, monkeypatch)
    confirmed = _detail(world)["follow_confirmed"]
    ts = _thread(world, ENG_API, world.now[0], [world.now[0] + timedelta(minutes=1)])
    world.advance(900)
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    assert docs.written() == [first, _thread_uri(ENG_API, ts)]
    assert _detail(world)["follow_confirmed"] == confirmed


def test_a_followed_channel_s_copies_carry_its_name_and_a_rename_retags_them(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a followed channel's copies are written without `channel:<name>`, or
    when a rename upstream leaves the old name on them: the resolution names the entry
    again, and the catalogue leg, reading the names from the sync state, rewrites the tag
    of each copy the turn does not write again (its chunks copied, nothing embedded
    again: `test_catalog_retag`)."""
    from server.knowledge.app import catalog_tags
    from server.knowledge.domain import card_tags

    uri = _reading(world, docs, monkeypatch)
    [(written, _, _)] = docs.items
    assert written["channel_name"] == "eng-api"  # the write stamps channel:<it>
    src = _stored(world)
    stamped = card_tags.managed(
        card_tags.Wanted(prefixes=card_tags.managed_prefixes(src)),
        uri=uri,
        metadata={},
        channel_name=written["channel_name"],
    )
    assert "channel:eng-api" in stamped

    world.slack.channel(ENG_API, "eng-platform")
    world.advance(900)
    assert _turn(world, src, monkeypatch).status == "ok"
    assert _entries(world)[ENG_API]["name"] == "eng-platform"

    async def read_card_tags(keys: Any) -> dict[Any, Any]:
        return {}

    async def read_states_of(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        return {key: world.store.states[src.name] for key in keys}

    monkeypatch.setattr(catalog_tags.catalog_store, "read_card_tags", read_card_tags)
    monkeypatch.setattr(catalog_tags.source_store, "read_states_of", read_states_of)
    owner = catalog_tags.source_owner(src)
    assert owner is not None
    [wanted] = asyncio.run(catalog_tags.wanted_of([owner]))
    want = card_tags.managed(wanted, uri=uri, metadata={})
    assert card_tags.needs_rewrite(stamped, [], want, wanted.prefixes)
    retagged = card_tags.rewritten(stamped, [], want, wanted.prefixes)
    assert "channel:eng-platform" in retagged and "channel:eng-api" not in retagged


def test_a_channel_item_the_follow_item_matches_is_read_once_as_the_item(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, items=[{"type": "follow", "include": ["design", "random"]}])
    assert sorted(i["type"] for i in src.items) == ["channel", "follow"]
    _turn(world, src, monkeypatch)
    entries = _entries(world)
    assert entries[DESIGN]["follow"] == "" and _read(world) == {DESIGN}
    assert [cid for cid, e in entries.items() if e["follow"]] == ["C0123ABCF"]


@pytest.mark.parametrize("failure", ["refused", "past_the_pages", "no_notice"])
def test_a_failed_resolution_follows_nothing_new_and_retires_nothing(
    world: _World,
    docs: _Docs,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Fails when a resolution that failed follows a new channel or retires one, or when
    one that failed after a listing stops reading the channels read that it lists."""
    uri = _reading(world, docs, monkeypatch)
    world.slack.channel("C0000ENG4", "eng-new")
    if failure == "refused":
        world.slack.queue("users.conversations", refused("internal_error"))
    elif failure == "no_notice":
        world.titles.clear()  # the namespace title is unread
    else:
        _past_the_pages(world)
    world.advance(900)
    result = _turn(world, _stored(world), monkeypatch)
    assert result.kind_state["follow_read"] == "failed"
    assert "follow_resolved_at" not in result.kind_state
    assert docs.retired == [] and docs.rows.keys() == {uri}
    # A failed listing reads no followed channel; a listing read reads on the ones it lists.
    assert (ENG_API in _read(world)) is (failure != "refused")
    assert "C0000ENG4" not in _entries(world)
    assert _entries(world)[ENG_API]["follow"] == "reading"
    if failure == "past_the_pages":
        pages = _requests_of(world, "users.conversations")
        assert len(pages) == source_sync_slack.FOLLOW_CHANNEL_PAGES
    # One warning says why, with no response text. Warnings alone are counted: the earlier
    # turns' INFO lines name the follow item too, and are captured once a module collected
    # in the same process sets the root logger to INFO at import (server.main does).
    said = {
        "refused": "follow listing failed: ",
        "no_notice": "follow notice not built",
        "past_the_pages": f"follow listing past {source_sync_slack.FOLLOW_CHANNEL_PAGES} pages",
    }
    [warned] = [
        r.getMessage()
        for r in caplog.records
        if r.levelno >= logging.WARNING and "follow" in r.getMessage()
    ]
    assert said[failure] in warned


def test_a_channel_the_app_left_stops_after_two_turns_and_is_read_again_on_rejoin(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = _reading(world, docs, monkeypatch)
    world.slack.channel(ENG_API, "eng-api", member=False)
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "reading" and docs.retired == []
    assert ENG_API not in _read(world)
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "stopped"
    assert docs.retired == [uri] and docs.decided[-1] == ("store_retired", "scope_change")

    world.slack.channel(ENG_API, "eng-api")
    world.advance(900)
    docs.items.clear()
    assert _turn(world, _stored(world), monkeypatch).status == "ok"
    assert _entries(world)[ENG_API]["follow"] == "reading"
    assert docs.written() == [uri]


def test_a_waiting_channel_the_app_left_leaves_the_work_list_after_two_turns_nothing_read(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Removing the app from a channel settles its wait without a notice: fails when the
    channel is read or looked up, still waits after two turns, or still counts in the
    pending count, the oldest wait or the admin work list."""
    from server.knowledge.app import worklist as knowledge_worklist

    src = _following(world)
    _turn(world, src, monkeypatch)
    world.slack.channel(ENG_API, "eng-api", member=False)
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "pending_notice"
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)

    assert ENG_API not in _entries(world)
    assert ENG_API not in {
        r.url.params.get("channel")
        for method in ("conversations.history", "conversations.info", "conversations.replies")
        for r in _requests_of(world, method)
    }
    detail = _detail(world)
    assert detail["follow_pending_count"] == 1
    assert detail["follow_pending_oldest"]["id"] == ENG_WEB
    assert docs.items == []
    monkeypatch.setattr(knowledge_worklist, "sources_store", world.store)
    total, capped, entries = asyncio.run(knowledge_worklist.channels_waiting(ORG, NS, 10, None))
    assert (total, capped, [(e.target_key, e.ref) for e in entries]) == (
        1,
        False,
        [("eng-slack", ENG_WEB)],
    )


def test_a_followed_channel_deleted_is_removed_as_a_deleted_channel(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    uri = _reading(world, docs, monkeypatch)
    del world.slack.channels[ENG_API]
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    entry = _entries(world)[ENG_API]
    assert (entry["follow"], entry["status"]) == ("reading", "channel_not_found")
    assert docs.removals == [("store_deleted", [uri])] and docs.retired == []


def test_a_read_channel_turned_private_is_removed_while_the_listing_runs_past_its_pages(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a followed channel read that turned private is looked up only on a turn
    whose resolution reads: where the listing always runs past its pages, its copies would
    stay searchable."""
    uri = _reading(world, docs, monkeypatch)
    world.slack.channel(ENG_API, "eng-api", private=True)
    _past_the_pages(world)
    world.advance(900)
    result = _turn(world, _stored(world), monkeypatch)
    assert result.kind_state["follow_read"] == "failed"
    entry = _entries(world)[ENG_API]
    assert (entry["follow"], entry["status"]) == ("reading", "channel_private")
    assert docs.removals == [("channel_change", [uri])] and docs.retired == []


def test_the_lookups_of_channels_a_listing_misses_take_turns_past_their_bound(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when each turn's lookups start from the same channel: while the listing keeps
    missing more read channels than FOLLOW_LOOKUPS, one past the bound that turned private
    would never be asked."""
    monkeypatch.setattr(source_sync_slack, "FOLLOW_LOOKUPS", 1)
    _turn(world, _following(world), monkeypatch)
    world.advance(3600)
    _confirm(world, monkeypatch, ENG_API, ENG_WEB)
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _read(world) == {ENG_API, ENG_WEB}
    # #eng-api stays readable but moves past the listing's pages; #eng-web turns private.
    _past_the_pages(world)
    world.slack.channels[ENG_API] = world.slack.channels.pop(ENG_API)
    world.slack.channel(ENG_WEB, "eng-web", private=True)
    seen = []
    for _ in range(2):
        world.advance(900)
        _turn(world, _stored(world), monkeypatch)
        seen.append(_entries(world)[ENG_WEB]["status"])
    assert seen == ["ok", "channel_private"]


def test_a_channel_matched_by_an_older_source_is_left_to_it(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.slack.channel(ENG_API, "eng-api")
    _added(world, name="eng-slack", links=[f"https://acme.slack.com/archives/{ENG_API}"])
    later = asyncio.run(
        app.handle_knowledge_source_add(
            _add(name="eng-slack-2", links=None, items=[FOLLOW], members_notified=False)
        )
    )
    src = world.store.rows[(ORG, NS, later.name)]
    _turn(world, src, monkeypatch)
    entries = json.loads(world.store.states[src.name]["detail"])["slack_channels"]
    assert entries[ENG_API]["follow"] == "overlap"


def test_past_the_follow_limit_the_rest_are_named_and_not_read(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 1)
    src = _following(world)
    result = _turn(world, src, monkeypatch)
    assert result.kind_state["follow_skipped"] == ["eng-web"]
    assert result.kind_state["follow_skipped_count"] == 1
    assert _entries(world)[ENG_WEB]["follow"] == "follow_capped"


def test_a_read_channel_the_follow_limit_left_out_is_removed_once_shared(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a channel read before a lower follow limit left it out keeps its copies
    after it is shared with another organisation: no channel check reads it, and the
    source still holds its copies."""
    _turn(world, _following(world), monkeypatch)
    world.advance(3600)
    _confirm(world, monkeypatch, ENG_API, ENG_WEB)
    uri = _thread_uri(ENG_WEB, _thread(world, ENG_WEB, world.now[0], [world.now[0]]))
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert docs.written() == [uri]
    # The lower limit keeps #eng-api, first by name, and leaves #eng-web out, its copies kept.
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 1)
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_WEB]["follow"] == "follow_capped" and docs.retired == []
    world.slack.channel(ENG_WEB, "eng-web", external=True)
    world.advance(900)
    _turn(world, _stored(world), monkeypatch)
    entry = _entries(world)[ENG_WEB]
    assert (entry["follow"], entry["status"]) == ("follow_capped", "channel_external")
    assert docs.removals == [("channel_change", [uri])] and docs.retired == []


def test_a_wider_window_names_the_followed_channels_read_and_asks_their_full_walk(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a wider window leaves a followed channel it reads further back in out of
    the channels to post the notice in, or asks no full pass on a source that follows its
    channels alone: their walks would reach the new floor only at the next daily walk."""
    _reading(world, docs, monkeypatch)
    assert not _detail(world).get("full")
    detail = _refusal(app.handle_knowledge_source_update(_update(backfill_days=60)))
    assert detail["reason"] == "members_not_notified"
    assert detail["channels"] == [{"id": ENG_API, "name": "eng-api", "status": "ok"}]
    body = _update(backfill_days=60, members_notified=True)
    asyncio.run(app.handle_knowledge_source_update(body))
    state = _detail(world)
    assert state["full"] is True and state["requested_at"]


# ---- confirm_channels -------------------------------------------------------------------


def test_a_confirmation_without_the_attestation_answers_the_notice_and_writes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _following(world), monkeypatch)
    before = dict(world.store.states)
    body = _update(confirm_channels=[ENG_API])
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert (detail["reason"], detail["notice"]) == ("members_not_notified", _notice())
    assert detail["channels"] == [{"id": ENG_API, "name": "eng-api", "status": "pending_notice"}]
    assert world.store.states == before


def test_a_confirmation_when_the_notice_cannot_be_built_is_refused_and_writes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a confirmation is stored without the notice it names: the turn would
    start reading under no notice."""
    _turn(world, _following(world), monkeypatch)
    before = dict(world.store.states)
    world.titles.clear()  # the namespace title is unread
    with pytest.raises(LoomServerError) as e:
        _confirm(world, monkeypatch, ENG_API)
    detail = e.value.to_detail()
    assert (detail["code"], detail["reason"]) == ("PRECONDITION_FAILED", "notice_unread")
    assert world.store.states == before


def test_a_confirmation_naming_channels_no_longer_waiting_names_them_and_writes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _following(world), monkeypatch)
    _confirm(world, monkeypatch, ENG_API)
    before = dict(world.store.states)
    with pytest.raises(LoomServerError) as e:
        _confirm(world, monkeypatch, ENG_API, ENG_WEB, ENG_OLD)
    detail = e.value.to_detail()
    assert detail["reason"] == "not_pending"
    assert [c["id"] for c in detail["channels"]] == [ENG_API, ENG_OLD]
    assert world.store.states == before


def test_a_confirmation_of_a_stale_notice_is_refused_with_the_new_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _following(world), monkeypatch)
    with pytest.raises(LoomServerError) as e:
        _confirm(world, monkeypatch, ENG_API, expected_notice_sha256="0" * 64)
    detail = e.value.to_detail()
    assert (detail["reason"], detail["notice"]) == ("notice_changed", _notice())
    out = _confirm(world, monkeypatch, ENG_API, expected_notice_sha256=sha256_text(_notice()))
    assert out.confirmed == [ENG_API]


def test_a_channel_confirmed_before_the_notice_changed_is_confirmed_again(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _following(world), monkeypatch)
    world.advance(60)
    _confirm(world, monkeypatch, ENG_API)
    titles = world.titles
    titles[0] = "Platform"  # the notice names the namespace by its new title
    changed = sha256_text(_notice().replace("Engineering", "Platform"))
    assert _confirm(world, monkeypatch, ENG_API).confirmed == [ENG_API]
    assert _detail(world)["follow_confirmed"][ENG_API]["notice_sha256"] == changed
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert _entries(world)[ENG_API]["follow"] == "reading" and _read(world) == {ENG_API}


def test_a_channel_confirmed_for_a_notice_changed_since_is_shown_waiting(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when inspect or the admin work list shows a channel confirmed for an older
    notice as settled: no turn reads it until the current notice is confirmed."""
    from server.knowledge.app import worklist as knowledge_worklist

    monkeypatch.setattr(knowledge_worklist, "sources_store", world.store)

    def listed() -> list[str]:
        _, _, entries = asyncio.run(knowledge_worklist.channels_waiting(ORG, NS, 10, None))
        return sorted(e.ref for e in entries)

    _turn(world, _following(world), monkeypatch)
    world.advance(60)
    _confirm(world, monkeypatch, ENG_API)
    assert listed() == [ENG_WEB]
    world.titles[0] = "Platform"  # the notice names the namespace by its new title
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
        )
    )
    assert [(c.id, c.follow, c.read_from) for c in seen.channels] == [
        (ENG_API, "pending_notice", ""),
        (ENG_WEB, "pending_notice", ""),
    ]
    assert seen.follow is not None and seen.follow.pending == 2
    assert listed() == [ENG_API, ENG_WEB]


def test_an_exclude_pattern_over_a_waiting_channel_settles_it_on_every_reader_at_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the work list, the source's details, its waiting count or the confirm
    path disagree on a waiting channel a new exclude pattern matches: each leaves it out
    at once, before a turn whose resolution lists it drops it with nothing read."""
    from server.knowledge.app import worklist as knowledge_worklist

    monkeypatch.setattr(knowledge_worklist, "sources_store", world.store)
    _turn(world, _following(world), monkeypatch)
    since = slack_domain.iso_second(world.now[0])
    world.advance(60)
    narrowed = {"type": "follow", "include": ["eng-*"], "exclude": ["eng-old", "eng-api"]}
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[narrowed])))
    # No turn ran since: the stored entry still waits.
    assert _entries(world)[ENG_API]["follow"] == "pending_notice"

    _, _, listed = asyncio.run(knowledge_worklist.channels_waiting(ORG, NS, 10, None))
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
        )
    )
    assert [e.ref for e in listed] == [ENG_WEB]
    for channels in (out.channels, seen.channels):
        assert [(c.id, c.follow) for c in channels] == [(ENG_WEB, "pending_notice")]
    for follow in (seen.follow, _follow(world)):
        assert follow is not None
        assert (follow.pending, follow.oldest_pending_since) == (1, since)
    before = dict(world.store.states)
    with pytest.raises(LoomServerError) as e:
        _confirm(world, monkeypatch, ENG_API, ENG_WEB)
    detail = e.value.to_detail()
    assert (detail["reason"], [c["id"] for c in detail["channels"]]) == ("not_pending", [ENG_API])
    assert world.store.states == before

    assert _confirm(world, monkeypatch, ENG_WEB).confirmed == [ENG_WEB]
    # The stored count and oldest wait, which ops.incidents and the gauge read, agree.
    stored = _detail(world)
    assert (stored["follow_pending_count"], stored["follow_pending_oldest"]) == (0, {})
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert ENG_API not in _entries(world) and _read(world) == {ENG_WEB}
    assert docs.items == []


def test_a_confirmed_channel_a_new_exclude_pattern_matches_leaves_the_details_at_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the source's details show a channel confirmed for the current notice,
    read or waiting, after a new exclude pattern matches it and before any turn ran, or
    when the next turn reads it."""
    _turn(world, _following(world), monkeypatch)
    assert _confirm(world, monkeypatch, ENG_API).confirmed == [ENG_API]

    def shown() -> list[tuple[str, str]]:
        seen = asyncio.run(
            app.handle_knowledge_source_inspect(
                KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
            )
        )
        return [(c.id, c.follow) for c in seen.channels]

    assert (ENG_API, "reading") in shown()
    world.advance(60)
    narrowed = {"type": "follow", "include": ["eng-*"], "exclude": ["eng-old", "eng-api"]}
    out = asyncio.run(app.handle_knowledge_source_update(_update(add_items=[narrowed])))
    for channels in ([(c.id, c.follow) for c in out.channels], shown()):
        assert channels == [(ENG_WEB, "pending_notice")]
    world.advance(60)
    _turn(world, _stored(world), monkeypatch)
    assert ENG_API not in _entries(world) and _read(world) == set()
    assert docs.items == []


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"confirm_channels": ["G0123ABCD"]}, "is not a channel id of this source"),
        ({"confirm_channels": [ENG_API], "add_links": [LINK]}, "confirm_channels"),
        ({"confirm_channels": [ENG_API], "backfill_days": 60}, "confirm_channels"),
        ({"expected_notice_sha256": "a" * 64, "mine_decisions": False}, "goes with confirm"),
    ],
)
def test_a_confirmation_with_anything_else_is_refused(
    world: _World, monkeypatch: pytest.MonkeyPatch, body: dict[str, Any], message: str
) -> None:
    _turn(world, _following(world), monkeypatch)
    before = dict(world.store.states)
    detail = _refusal(app.handle_knowledge_source_update(_update(members_notified=True, **body)))
    assert detail["code"] == "BAD_CONFIG" and message in detail["message"]
    assert world.store.states == before


def test_confirm_channels_is_bounded_on_the_wire() -> None:
    ids = [f"C{n:08d}" for n in range(101)]
    with pytest.raises(ValueError):
        KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="eng-slack", confirm_channels=ids)


def test_the_update_audit_row_names_the_confirmed_channels_and_the_notice_s_hash(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn(world, _following(world), monkeypatch)
    out = _confirm(world, monkeypatch, ENG_API)
    body = _update(confirm_channels=[ENG_API], members_notified=True)
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert subject["confirmed_channels"] == [ENG_API]
    assert subject["members_notified"] is True
    assert subject["notice_sha256"] == sha256_text(_notice())
    assert "eng-api" not in json.dumps(subject)


# ---- list and inspect -------------------------------------------------------------------


def test_list_counts_the_follow_item_s_channels_and_inspect_names_them(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_follow_max_channels", 1)
    _turn(world, _following(world), monkeypatch)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
        )
    )
    since = slack_domain.iso_second(world.now[0])
    every = [(ENG_API, "pending_notice"), (ENG_WEB, "follow_capped")]
    # A list page holds many sources: it answers the channels read and counts the others.
    for entry, skipped, channels in ((listed.sources[0], [], []), (seen, ["eng-web"], every)):
        follow = entry.follow
        assert follow is not None
        assert (follow.include, follow.exclude) == (["eng-*"], ["eng-old"])
        assert (follow.read, follow.resolved_at, follow.pending) == ("ok", since, 1)
        assert (follow.oldest_pending_since, follow.skipped_count) == (since, 1)
        assert follow.skipped == skipped
        assert [(c.id, c.follow) for c in entry.channels] == channels
    # The notice inspect shows, whose hash its printed command sends, is the one a
    # confirmation is checked against.
    assert seen.notice == _notice()
    out = _confirm(world, monkeypatch, ENG_API, expected_notice_sha256=sha256_text(seen.notice))
    assert out.confirmed == [ENG_API]
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert [(c.id, c.follow) for c in listed.sources[0].channels] == [(ENG_API, "reading")]
    assert _follow(world).pending == 0
