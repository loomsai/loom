"""A `slack` source's turn under the sync gate: retention bounds the walk and keeps out a
thread past it, a thread removed for retention comes back with a new reply, the opt-out
reaction removes a thread or leaves a message out of its day, and exclusion rules judge a
thread on its listing and a channel-day per message, over the fakes of
`test_knowledge_source_sync_slack`."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.code.app.index.pass_budget import PassBudget
from server.core.errors import OverloadedError
from server.knowledge.app import discussion_writes, source_gate, source_sync, source_sync_slack
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.discussion import ItemMeta
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.source_rules import Rule, RuleSet, parse_rule
from server.knowledge.domain.sources import source_tag
from server.knowledge.store import source_governance as gov_store
from tests.unit.slack_fake import SCOPES, refused
from tests.unit.test_knowledge_source_slack import DESIGN, LEADERSHIP, T0, _added, _turn, _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import (
    ANA,
    BEN,
    _archived,
    _day_uri,
    _Docs,
    _msg,
    _requests_of,
    _thread,
    _thread_uri,
    _ts,
)
from tests.unit.test_knowledge_source_sync_slack import docs as docs

REACTION = "no_entry_sign"
CAROL = "U0000CAR1"
WRITE_ITEM = discussion_writes.write_item  # the real one, which the `docs` fixture replaces


def _rule(world: _World, rule_id: str, kind: str, value: dict[str, str], *, age_s: float) -> Rule:
    """An active rule of the source, saved `age_s` seconds before the turn's now."""
    rule_kind, v, keys = parse_rule("slack", kind, value, "")
    rule = Rule(rule_id, rule_kind, v, keys, "", "", world.now[0] - timedelta(seconds=age_s))
    rules = world.rules.rules if world.rules is not None else ()
    world.rules = RuleSet((*rules, rule), kind="slack")
    return rule


def _reacted(message: dict[str, Any], name: str = REACTION) -> dict[str, Any]:
    message["reactions"] = [{"name": name, "users": [BEN], "count": 1}]
    return message


def _with_reactions(world: _World) -> None:
    world.slack.scopes = SCOPES + ",reactions:read"


def _replies_read(world: _World) -> list[str]:
    return [r.url.params["ts"] for r in _requests_of(world, "conversations.replies")]


def _upserts(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The upserts the turn's writes send through the real `write_item` and
    `write_document`, with the check before the write, recorded instead of stored."""
    sent: list[Any] = []

    async def upsert(request: Any, **kw: Any) -> None:
        sent.append(request)

    monkeypatch.setattr(source_sync_slack.discussion_writes, "write_item", WRITE_ITEM)
    monkeypatch.setattr(source_sync.writes, "handle_knowledge_upsert", upsert)
    return sent


def _source_head(docs: _Docs, src: Any, uri: str) -> None:
    """The stored copy at `uri` the source's, at its row's revision, as its head says."""
    stored = {"source_revision": docs.rows[uri]["source_revision"]}
    docs.heads[uri] = docs.heads[uri]._replace(metadata=stored, tags=(source_tag(src.name),))


# ---- retention ---------------------------------------------------------------------------


def test_retention_keeps_out_a_thread_past_it_and_lists_no_day_before_the_cut_off(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose last message is past retention is fetched or written,
    when one with a reply inside it is not, or when the walk lists below the cut-off's
    UTC day."""
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    cutoff = world.now[0] - timedelta(days=30)
    day = slack_domain.day_start(cutoff.date())
    past = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    alive = _thread(world, DESIGN, day + timedelta(hours=3), [world.now[0] - timedelta(days=2)])
    older = _thread(world, DESIGN, day - timedelta(days=3), [world.now[0] - timedelta(days=1)])
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, alive)]
    assert past not in _replies_read(world) and older not in _replies_read(world)
    gate = world.gates[-1]
    assert list(gate.kept_now["retention"]) == [f"{DESIGN}/{past}"]
    oldest = {r.url.params["oldest"] for r in _requests_of(world, "conversations.history")}
    assert min(oldest, key=slack_domain.ts_key) == _ts(day)


def test_with_retention_a_stored_thread_started_before_the_cut_off_is_read_alone(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the walk lists the days of a stored thread started before the cut-off
    instead of reading its parent alone, or misses a reply, a deletion or the reaction."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30, optout_reaction=REACTION)
    _with_reactions(world)
    start = world.now[0] - timedelta(days=100)
    grown = _thread(world, DESIGN, start, [start + timedelta(hours=1), world.now[0]])
    gone = _thread(world, DESIGN, start + timedelta(hours=2), [start + timedelta(hours=3)])
    opted = _thread(world, DESIGN, start + timedelta(hours=4), [world.now[0]])
    _reacted(world.slack.threads[(DESIGN, opted)][0])
    for ts in (grown, gone, opted):
        docs.put(_thread_uri(DESIGN, ts), f"{DESIGN}/{ts}")
    world.slack.messages[DESIGN] = [m for m in world.slack.messages[DESIGN] if m["ts"] != gone]
    del world.slack.threads[(DESIGN, gone)]
    _turn(world, src, monkeypatch)
    # A parent read alone names its ts as both bounds; the probe for older history does not.
    asked = [r.url.params for r in _requests_of(world, "conversations.history")]
    alone = [p["oldest"] for p in asked if p.get("limit") == "1" and p.get("latest") == p["oldest"]]
    assert sorted(alone) == sorted([grown, gone, opted])
    assert _thread_uri(DESIGN, grown) in docs.written()
    assert sorted(docs.removals) == [
        ("optout", [_thread_uri(DESIGN, opted)]),
        ("store_deleted", [_thread_uri(DESIGN, gone)]),
    ]
    assert sorted(docs.decided) == [("optout", "opt_out"), ("store_deleted", "lookup")]


def test_with_retention_a_stored_thread_is_written_without_its_messages_past_it(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose last message is within retention is written with a
    message past it, the purge of its older version is not owed in the governance row
    (the turn's queue drops an entry past its bound or under a hold), a held thread loses
    a message, or a thread with the reaction is removed as retention rather than as an
    opt-out."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30, optout_reaction=REACTION)
    _with_reactions(world)
    start = world.now[0] - timedelta(days=100)
    recent = world.now[0] - timedelta(days=2)
    cut = _thread(world, DESIGN, start, [start + timedelta(hours=1), recent])
    held = _thread(world, DESIGN, start + timedelta(hours=2), [recent])
    opted = _thread(world, DESIGN, start + timedelta(hours=4), [recent])
    _reacted(world.slack.threads[(DESIGN, opted)][0])
    for ts in (cut, held, opted):
        docs.put(_thread_uri(DESIGN, ts), f"{DESIGN}/{ts}")
    docs.rows[_thread_uri(DESIGN, cut)]["first_message_at"] = start.isoformat()
    world.held = HeldSet({}, {_thread_uri(DESIGN, held): (1,)})
    result = _turn(world, src, monkeypatch)
    items = {i.meta.address: i for _, i, _ in docs.items}
    kept = items[_thread_uri(DESIGN, cut)]
    assert "the plan" not in kept.text and "reply 0" not in kept.text and "reply 1" in kept.text
    assert [t.said_at for t in kept.turn_map.turns] == [recent]
    assert kept.metadata["source_first_message_at"] == recent.isoformat()
    # The version that held them is owed the purge below the new head, never queued.
    assert world.owed == {src.name: {_thread_uri(DESIGN, cut): 2}}
    assert _thread_uri(DESIGN, cut) not in result.kind_state["slack_purge_below"]
    assert len(items[_thread_uri(DESIGN, held)].turn_map.turns) == 2  # a hold keeps it whole
    assert docs.removals == [("optout", [_thread_uri(DESIGN, opted)])]


def test_with_retention_a_cut_thread_keeps_its_start_and_a_starter_still_in_it(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose parent retention cut is stamped with its first kept
    message's time or writer instead of its parent's, or names a starter with no message
    left in it: the retention rewrite keeps the parent's time and drops such a starter."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30)
    start = world.now[0] - timedelta(days=100)
    recent = world.now[0] - timedelta(days=2)
    left = _thread(world, DESIGN, start, [recent])  # Ana's parent is cut, Ben's reply kept
    stays = _thread(world, DESIGN, start + timedelta(hours=1), [recent, recent])
    world.slack.threads[(DESIGN, stays)][2]["user"] = ANA  # Ana replies within retention
    for ts in (left, stays):
        docs.put(_thread_uri(DESIGN, ts), f"{DESIGN}/{ts}")
        docs.rows[_thread_uri(DESIGN, ts)]["first_message_at"] = start.isoformat()
    _turn(world, src, monkeypatch)
    listed = {item.meta.address: (f, item) for f, item, _ in docs.items}
    f, item = listed[_thread_uri(DESIGN, left)]
    assert "the plan" not in item.text
    assert (f["createdTime"], f["author"]) == (start.isoformat(), "")
    f, _ = listed[_thread_uri(DESIGN, stays)]
    assert f["createdTime"] == (start + timedelta(hours=1)).isoformat()
    assert f["author"] == "Ana Lima"


def test_with_retention_a_cut_whose_purge_cannot_be_owed_writes_nothing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the sync writes a thread without its messages past retention while the
    purge of its older version is not owed: once the head is cut no pass selects the
    thread again, and that version would keep the messages."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30)
    start = world.now[0] - timedelta(days=100)
    ts = _thread(world, DESIGN, start, [world.now[0] - timedelta(days=2)])
    uri = _thread_uri(DESIGN, ts)
    docs.put(uri, f"{DESIGN}/{ts}")
    docs.rows[uri]["first_message_at"] = start.isoformat()

    async def busy(*args: Any, **kw: Any) -> dict[str, Any]:
        raise OverloadedError("the namespace's sources are busy")

    monkeypatch.setattr(gov_store, "update_state", busy)
    result = _turn(world, src, monkeypatch)
    assert docs.written() == [] and docs.heads[uri].revision == 1
    assert result.waits[f"{DESIGN}/{ts}"][2] == "write_failed:OverloadedError"


def test_with_retention_a_cut_shorter_than_a_length_rule_leaves_its_copy_to_governance(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose retention cut leaves less text than a length rule asks
    keeps serving its older copy, with the messages past retention, while new replies
    keep it in the window: the refused write notes that copy for governance to remove
    (`rule_stale`), as a listing's exclusion does."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30)
    start = world.now[0] - timedelta(days=100)
    ts = _thread(
        world, DESIGN, start, [start + timedelta(hours=1), world.now[0] - timedelta(days=2)]
    )
    uri = _thread_uri(DESIGN, ts)
    docs.put(uri, f"{DESIGN}/{ts}")
    docs.rows[uri]["first_message_at"] = start.isoformat()
    _source_head(docs, src, uri)
    _rule(world, "r_1", "min_length", {"chars": "500"}, age_s=10)
    sent = _upserts(monkeypatch)
    _turn(world, src, monkeypatch)
    gate = world.gates[-1]
    assert sent == [] and list(gate.kept_now["r_1"]) == [f"{DESIGN}/{ts}"]
    assert gate.rule_stale == {uri: "r_1"}


def test_an_edited_thread_a_length_rule_refuses_at_its_stored_revision_leaves_its_copy(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread edited below a length rule keeps serving its text from before
    the edit: its revision, its newest reply's time, does not move on an edit, so the
    refused write notes the stored copy at that same revision for governance
    (`rule_stale`)."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    reply = day + timedelta(minutes=5)
    ts = _thread(world, DESIGN, day, [reply])
    world.slack.threads[(DESIGN, ts)][0]["edited"] = {"ts": _ts(world.now[0])}
    uri = _thread_uri(DESIGN, ts)
    _stored_at(docs, uri, f"{DESIGN}/{ts}", reply)  # the revision the listing names
    _source_head(docs, src, uri)
    _rule(world, "r_1", "min_length", {"chars": "500"}, age_s=10)
    sent = _upserts(monkeypatch)
    _turn(world, src, monkeypatch)
    gate = world.gates[-1]
    assert _replies_read(world) == [ts]  # read again for the edit
    assert sent == [] and list(gate.kept_now["r_1"]) == [f"{DESIGN}/{ts}"]
    assert gate.rule_stale == {uri: "r_1"}


def test_a_thread_edited_back_to_its_stored_text_takes_its_governance_note_away(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread a length rule refused after an edit, then edited back to the
    text its stored copy holds, keeps the note for governance: the read finds the copy
    current, and governance would remove a copy that matches Slack and passes every
    rule. The write that follows the read decides the note."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    uri = _thread_uri(DESIGN, ts)
    parent = world.slack.threads[(DESIGN, ts)][0]
    parent["text"] = long_text = "the plan for the launch " * 30
    _turn(world, src, monkeypatch)
    assert docs.written() == [uri]
    _source_head(docs, src, uri)
    _rule(world, "r_1", "min_length", {"chars": "500"}, age_s=10)
    sent = _upserts(monkeypatch)
    world.advance(3600)
    parent.update(text="ok", edited={"ts": _ts(world.now[0])})
    _turn(world, src, monkeypatch)
    down = world.gates[-1]
    assert sent == [] and down.rule_stale == {uri: "r_1"}
    world.stale = dict(down.rule_stale)  # what the turn's state stores
    world.advance(3600)
    parent.update(text=long_text, edited={"ts": _ts(world.now[0])})
    _turn(world, src, monkeypatch)
    back = world.gates[-1]
    assert [r.source_uri for r in sent] == [uri] and back.kept_now == {}
    assert back.kind_state(whole=False)["rule_stale"] == {}


def test_with_retention_a_thread_another_held_source_tags_is_written_whole(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the sync cuts, and owes the purge of, a thread whose stored copy a hold
    covers through another source's tag, which the governance pass leaves as it is."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30)
    start = world.now[0] - timedelta(days=100)
    recent = world.now[0] - timedelta(days=2)
    tagged = _thread(world, DESIGN, start, [recent])
    free = _thread(world, DESIGN, start + timedelta(hours=2), [recent])
    for ts in (tagged, free):
        docs.put(_thread_uri(DESIGN, ts), f"{DESIGN}/{ts}")
        docs.rows[_thread_uri(DESIGN, ts)]["first_message_at"] = start.isoformat()
    uri = _thread_uri(DESIGN, tagged)
    docs.rows[uri]["last_message_ts"] = slack_domain.ts_of(recent)  # as its write stored it
    docs.heads[uri] = docs.heads[uri]._replace(tags=(f"source:{src.name}", "source:board-chat"))
    world.held = HeldSet({"board-chat": (3,)}, {})
    result = _turn(world, src, monkeypatch)
    items = {i.meta.address: i for _, i, _ in docs.items}
    assert len(items[uri].turn_map.turns) == 2
    assert len(items[_thread_uri(DESIGN, free)].turn_map.turns) == 1
    assert world.owed == {src.name: {_thread_uri(DESIGN, free): 2}}
    assert uri not in result.kind_state["slack_purge_below"]


def _removed_days(
    monkeypatch: pytest.MonkeyPatch, days: list[tuple[str, date]]
) -> list[tuple[str, date]]:
    """`retention_removed_days` answering `days` after the cursor; each call's cursor."""
    asked: list[tuple[str, date]] = []

    async def removed(
        org: str, ns: str, name: str, *, after: tuple[str, date]
    ) -> list[tuple[str, date]]:
        asked.append(after)
        return [d for d in days if d > after]

    monkeypatch.setattr(source_sync_slack.slack_removals, "retention_removed_days", removed)
    return asked


def test_a_thread_removed_for_retention_comes_back_with_a_new_reply(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a day Loom removed for retention is not read again, when a parent there
    whose new reply is inside retention is not written as a new item, or when one without
    a new reply costs a replies read."""
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    start = world.now[0] - timedelta(days=40)
    back = _thread(world, DESIGN, start, [start + timedelta(hours=1), world.now[0]])
    still = _thread(world, DESIGN, start + timedelta(hours=2), [start + timedelta(hours=3)])
    # A message with no reply when its day was removed, answered today: a thread now.
    first = _thread(world, DESIGN, start + timedelta(hours=4), [world.now[0]])
    asked = _removed_days(monkeypatch, [(DESIGN, start.date())])
    result = _turn(world, src, monkeypatch)
    assert asked == [("", date(1970, 1, 1))]
    assert {_thread_uri(DESIGN, back), _thread_uri(DESIGN, first)} <= set(docs.written())
    (item,) = [i for _, i, _ in docs.items if i.meta.address == _thread_uri(DESIGN, back)]
    assert item.meta.item_time == world.now[0]  # the new reply's time
    assert still not in _replies_read(world)
    rounds = result.kind_state[source_sync_slack.RETURNS]
    assert (rounds["after"], rounds["started"]) == ("", "")
    assert rounds["prev_started"]
    # A round that read all its days waits a week before the next statement.
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(asked) == 1


def test_the_retention_returns_cursor_carries_to_the_next_turn(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    first = (world.now[0] - timedelta(days=60)).date()
    days = [(DESIGN, first + timedelta(days=i)) for i in range(8)]
    asked = _removed_days(monkeypatch, days)
    result = _turn(world, src, monkeypatch)
    rounds = result.kind_state[source_sync_slack.RETURNS]
    read = [d for d in days if f"{d[0]}/{d[1].isoformat()}" <= rounds["after"]]
    assert 1 <= len(read) < len(days) and rounds["started"]
    assert source_sync_slack.RETURNS not in source_sync_slack.CHECKED_KEY
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert asked[-1] == read[-1]


def test_no_retention_reads_no_removal_record(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    asked = _removed_days(monkeypatch, [(DESIGN, date(2026, 10, 1))])
    _turn(world, src, monkeypatch)
    assert asked == []


def test_a_spent_rotation_phase_reads_no_removal_record(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the retention-returns round sends its records statement after the
    reply rounds spent the rotation's phase."""
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    asked = _removed_days(monkeypatch, [(DESIGN, (world.now[0] - timedelta(days=40)).date())])
    real_round = source_sync_slack._round

    async def spending_round(
        t: Any, queue: list[dict[str, str]], n: int, phase: PassBudget, key: str
    ) -> int:
        done = await real_round(t, queue, n, phase, key)
        phase.stop_after = phase.started
        return done

    monkeypatch.setattr(source_sync_slack, "_round", spending_round)
    _turn(world, src, monkeypatch)
    assert asked == []


# ---- the opt-out reaction ----------------------------------------------------------------


def test_a_thread_with_the_reaction_is_never_read_and_its_copy_is_removed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose first message carries the reaction is fetched, named or
    written, or when its stored copy stays (or is removed twice under a hold)."""
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    day = world.now[0] - timedelta(hours=3)
    new = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    stored = _thread(world, DESIGN, day + timedelta(minutes=10), [day + timedelta(minutes=20)])
    held = _thread(world, DESIGN, day + timedelta(minutes=30), [day + timedelta(minutes=40)])
    for ts in (new, stored, held):
        _reacted(world.slack.threads[(DESIGN, ts)][0])
    for ts in (stored, held):
        docs.put(_thread_uri(DESIGN, ts), f"{DESIGN}/{ts}")
    world.held = HeldSet({}, {_thread_uri(DESIGN, held): (1,)})
    result = _turn(world, src, monkeypatch)
    assert docs.items == [] and _replies_read(world) == []
    assert "users.info" not in world.slack.methods()
    ((cause, uris),) = docs.removals  # newest first, as the listing reads them
    assert (cause, sorted(uris)) == ("optout", [_thread_uri(DESIGN, t) for t in (stored, held)])
    assert result.skipped >= 3
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(docs.removals) == 1  # the deferred one is not handed on again


def test_an_archived_copy_with_the_reaction_is_removed_as_any_other(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the guard that keeps an archived copy on an absence answer also keeps it
    from a person's opt-out."""
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    day = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    _reacted(world.slack.threads[(DESIGN, ts)][0])
    uri = _thread_uri(DESIGN, ts)
    docs.put(uri, f"{DESIGN}/{ts}")
    _archived(docs, uri)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("optout", [uri])]


def test_a_lost_reactions_scope_fails_the_turn_before_any_listing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    result = _turn(world, src, monkeypatch)
    assert (result.status, result.error) == ("credential_invalid", source_sync_slack.REACTIONS_LOST)
    assert world.slack.methods() == ["auth.test"]


def test_an_unthreaded_message_with_the_reaction_leaves_its_day(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [
        _msg(day, "lunch?"),
        _reacted(_msg(day + timedelta(minutes=1), "keep me out", BEN)),
    ]
    _turn(world, src, monkeypatch)
    ((_, item, _),) = docs.items
    assert "lunch?" in item.text and "keep me out" not in item.text
    world.slack.messages[DESIGN][0] = _reacted(world.slack.messages[DESIGN][0])
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("optout", [_day_uri(DESIGN, day)])]


def test_a_reaction_seen_by_the_reply_round_removes_the_thread(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, backfill_days=60)
    world.set_controls(src, optout_reaction=REACTION)
    _with_reactions(world)
    start = world.now[0] - timedelta(days=20)
    ts = _thread(world, DESIGN, start, [start + timedelta(hours=1)])
    _turn(world, src, monkeypatch)
    assert _thread_uri(DESIGN, ts) in docs.written()
    _reacted(world.slack.threads[(DESIGN, ts)][0])  # the listing is not read again today
    world.slack.messages[DESIGN] = []
    for _ in range(4):
        world.advance(6 * 3600)
        _turn(world, src, monkeypatch)
    assert ("optout", [_thread_uri(DESIGN, ts)]) in docs.removals


# ---- exclusion rules ---------------------------------------------------------------------


def test_a_thread_rule_keeps_the_thread_out_on_its_listing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    out = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    kept = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    _rule(world, "r_1", "thread", {"channel_id": DESIGN, "thread_ts": out}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, kept)]
    assert _replies_read(world) == [kept]
    assert list(world.gates[-1].kept_now["r_1"]) == [f"{DESIGN}/{out}"]


@pytest.mark.parametrize("repliers", [1, 2], ids=["every_replier_listed", "one_left_out"])
def test_a_participant_rule_on_a_listed_replier_reads_no_replies(
    repliers: int, world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose listing names a replier a rule matches has its replies
    read, also when the listing leaves another replier out."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    parent = world.slack.threads[(DESIGN, ts)][0]
    parent.update(reply_users=[BEN], reply_users_count=repliers)
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.items == [] and _replies_read(world) == []
    assert list(world.gates[-1].kept_now["r_1"]) == [f"{DESIGN}/{ts}"]


def test_a_bot_author_rule_keeps_a_bot_s_thread_out_on_its_listing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread a bot started has its replies read or is written under a bot
    author rule, or when a person's thread is kept out with it."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    out = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    world.slack.threads[(DESIGN, out)][0].update(bot_id="B0000BOT1", subtype="bot_message")
    kept = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    _rule(world, "r_1", "author", {"non_human": "true"}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, kept)]
    assert _replies_read(world) == [kept]
    assert list(world.gates[-1].kept_now["r_1"]) == [f"{DESIGN}/{out}"]


def test_an_author_rule_judges_a_thread_by_its_starter_not_its_repliers(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    started = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    world.slack.threads[(DESIGN, started)][0]["user"] = BEN
    replied = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    _rule(world, "r_1", "author", {"author_id": BEN.lower()}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, replied)]
    assert _replies_read(world) == [replied]


def test_a_container_rule_keeps_the_channel_out_before_any_read(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    _rule(world, "r_1", "container", {"container_id": DESIGN}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.items == [] and _replies_read(world) == []
    assert list(world.gates[-1].kept_now["r_1"]) == [f"{DESIGN}/{ts}"]


def test_a_length_rule_decides_nothing_on_a_listing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a length rule keeps a thread out before its replies are read or counts
    it unchecked on its listing: the write decides it (`write_document`, which this fake
    stands in for)."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    first = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    second = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    _rule(world, "r_1", "min_length", {"chars": "200"}, age_s=10)
    _turn(world, src, monkeypatch)
    assert sorted(docs.written()) == sorted(_thread_uri(DESIGN, t) for t in (first, second))
    assert sorted(_replies_read(world)) == sorted([first, second])
    gate = world.gates[-1]
    assert "r_1" not in gate.kept_now and gate.unchecked_now == {}


def test_a_listing_that_names_too_few_repliers_reads_the_replies_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread whose listing leaves out repliers is judged on the listing
    alone, or when its replies are read twice for one write."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    hidden = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    shown = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    for ts in (hidden, shown):
        world.slack.threads[(DESIGN, ts)][0].update(reply_users=[], reply_users_count=1)
    world.slack.threads[(DESIGN, shown)][1]["user"] = CAROL
    world.slack.users[CAROL] = {"id": CAROL, "real_name": "Carol", "profile": {}}
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=10)
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, shown)]
    assert sorted(_replies_read(world)) == sorted([hidden, shown])


def test_an_unread_name_waits_when_a_rule_compares_emails(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    world.slack.threads[(DESIGN, ts)][0].update(reply_users=[BEN], reply_users_count=1)
    del world.slack.users[BEN]
    world.slack.queue("users.info", _server_error())
    _rule(world, "r_1", "participant", {"email": "c@x.io"}, age_s=10)
    result = _turn(world, src, monkeypatch)
    assert docs.items == []
    assert result.waits[f"{DESIGN}/{ts}"][2] == "participants_unreadable"


def _server_error() -> httpx.Response:
    return httpx.Response(500, json={"ok": False})


def test_a_channel_day_drops_a_rule_s_messages_once_the_rule_is_an_hour_old(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a young rule drops a message the stored day may hold, when an older one
    keeps it, or when a day whose every message is dropped is removed as deleted."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [
        _msg(day, "from ana"),
        _msg(day + timedelta(minutes=1), "from ben", BEN),
    ]
    _turn(world, src, monkeypatch)
    assert "from ben" in docs.items[-1][1].text
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=600)
    world.advance(900)
    young = _turn(world, src, monkeypatch)
    assert len(docs.items) == 1 and young.skipped >= 1
    world.rules = None
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=3700)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert "from ben" not in docs.items[-1][1].text and "from ana" in docs.items[-1][1].text
    assert list(world.gates[-1].kept_now["r_1"]) == [f"{DESIGN}/{_ts(day + timedelta(minutes=1))}"]
    _rule(world, "r_2", "participant", {"slack_user_id": ANA}, age_s=3700)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("rule", [_day_uri(DESIGN, day)])]
    assert docs.decided == [("rule", "rule")]


def test_a_new_message_a_rule_drops_is_left_out_at_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [_msg(day, "from ana")]
    _turn(world, src, monkeypatch)
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=60)
    world.slack.messages[DESIGN].append(_msg(day + timedelta(minutes=1), "from ben", BEN))
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(docs.items) == 1  # the kept set is unchanged: nothing written


def test_the_turn_state_keeps_the_returns_round(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    _turn(world, src, monkeypatch)
    detail = json.loads(world.store.states[src.name]["detail"])
    assert detail[source_sync_slack.RETURNS] == {"after": "", "started": "", "prev_started": ""}


# ---- what the gate is asked, and what each check costs ----------------------------------


class _Spy:
    """Every `Gate.check` (item id, final, item rules only) and `Gate.kept` (reason, item
    id, prior) of the turns run while it is installed."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.checks: list[tuple[str, bool, bool]] = []
        self.kept: list[tuple[str, str, dict[str, str] | None]] = []
        check, kept = source_gate.Gate.check, source_gate.Gate.kept

        def spied_check(gate: source_gate.Gate, meta: ItemMeta, *, final: bool = True) -> str:
            self.checks.append((meta.item_id, final, meta.item_rules_only))
            return check(gate, meta, final=final)

        def spied_kept(
            gate: source_gate.Gate,
            reason: str,
            meta: ItemMeta,
            *,
            prior: dict[str, str] | None = None,
        ) -> None:
            self.kept.append((reason, meta.item_id, prior))
            kept(gate, reason, meta, prior=prior)

        monkeypatch.setattr(source_gate.Gate, "check", spied_check)
        monkeypatch.setattr(source_gate.Gate, "kept", spied_kept)

    def listed(self, item_id: str) -> list[bool]:
        """The finality of each check of `item_id` on its own listing or re-read meta."""
        return [final for i, final, rules_only in self.checks if i == item_id and not rules_only]


def _stored_at(docs: _Docs, uri: str, file_id: str, revision: datetime) -> None:
    """A copy an earlier turn wrote, at `revision`."""
    docs.put(uri, file_id)
    docs.rows[uri]["source_revision"] = source_sync.stamp_of(revision)


def _no_rotation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The reply rotation left out: it re-reads a few stored threads a turn on its own."""

    async def nothing(t: Any) -> None:
        return None

    monkeypatch.setattr(source_sync_slack, "_recheck", nothing)


def test_an_unchanged_relisting_asks_slack_for_nothing_and_counts_nothing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread listed again at its stored revision costs a replies read, a
    name lookup or a write, or counts a rule its listing cannot judge as unchecked."""
    src = _added(world)
    repliers = [f"U00000R{i:02d}" for i in range(6)]
    for r in repliers:
        world.slack.users[r] = {"id": r, "real_name": f"Replier {r}", "profile": {}}
    start = world.now[0] - timedelta(hours=3)
    for i in range(100):
        at = start + timedelta(seconds=30 * i)
        ts = _thread(world, DESIGN, at, [at + timedelta(seconds=10)])
        # Slack lists five repliers of six: the listing alone cannot judge a participant.
        world.slack.threads[(DESIGN, ts)][0].update(reply_users=repliers[:5], reply_users_count=6)
    _rule(world, "r_1", "participant", {"email": "c@x.io"}, age_s=7200)
    _turn(world, src, monkeypatch, left=200)
    assert len(docs.written()) == 100
    _no_rotation(monkeypatch)
    source_sync_slack._CACHE.clear()  # any name lookup would reach Slack
    world.advance(900)
    _turn(world, src, monkeypatch, left=200)
    assert _replies_read(world) == [] and "users.info" not in world.slack.methods()
    assert len(docs.items) == 100
    assert world.gates[-1].unchecked_now == {}


def test_without_rules_each_thread_is_checked_once_and_a_moved_copy_is_handed_on(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a thread is checked more than once on its listing, is read before its
    fetch with no rule to judge, or a copy kept out at its own revision is handed on as
    stale (or one at another revision is not)."""
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    spy = _Spy(monkeypatch)
    day = slack_domain.day_start((world.now[0] - timedelta(days=30)).date())
    recent = world.now[0] - timedelta(hours=3)
    new = _thread(world, DESIGN, recent, [recent + timedelta(minutes=5)])
    same = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    moved = _thread(world, DESIGN, day + timedelta(hours=3), [day + timedelta(hours=4)])
    _stored_at(docs, _thread_uri(DESIGN, same), f"{DESIGN}/{same}", day + timedelta(hours=2))
    _stored_at(docs, _thread_uri(DESIGN, moved), f"{DESIGN}/{moved}", day + timedelta(hours=3))
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, new)] and _replies_read(world) == [new]
    # Checked as final unless `sync_item` skips the item unchanged.
    assert spy.listed(f"{DESIGN}/{new}") == [True] == spy.listed(f"{DESIGN}/{moved}")
    assert spy.listed(f"{DESIGN}/{same}") == [False]
    kept = {item: prior for _, item, prior in spy.kept}
    assert kept[f"{DESIGN}/{same}"] is None
    assert (kept[f"{DESIGN}/{moved}"] or {})["source_uri"] == _thread_uri(DESIGN, moved)


@pytest.mark.parametrize("rule", [None, "slack_id"])
def test_a_failed_name_lookup_no_rule_compares_writes_the_member_id(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch, rule: str | None
) -> None:
    """Fails when a thread waits on a name no rule compares, or is not written with the
    member's id where the name could not be read."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    ts = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    world.slack.threads[(DESIGN, ts)][0].update(reply_users=[BEN], reply_users_count=1)
    for _ in range(8):
        world.slack.queue("users.info", _server_error())
    if rule:
        _rule(world, "r_1", "participant", {"slack_user_id": CAROL}, age_s=7200)
    result = _turn(world, src, monkeypatch)
    ((_, item, _),) = docs.items
    assert BEN in item.text and "Ben Ode" not in item.text
    assert f"{DESIGN}/{ts}" not in result.waits


def test_a_channel_lost_during_the_participant_read_ends_its_legs_and_waits_nothing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a channel error on the replies read a rule needs is recorded as the
    thread's wait, or the channel's listing goes on to its other threads."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    older = _thread(world, DESIGN, day, [day + timedelta(minutes=5)])
    newer = _thread(world, DESIGN, day + timedelta(hours=1), [day + timedelta(hours=2)])
    for ts in (older, newer):
        world.slack.threads[(DESIGN, ts)][0].update(reply_users=[], reply_users_count=1)
    _rule(world, "r_1", "participant", {"slack_user_id": CAROL}, age_s=7200)
    world.slack.queue("conversations.replies", refused("channel_not_found"))
    result = _turn(world, src, monkeypatch)
    assert result.status == "failed" and "channel_not_found" in result.error
    assert _replies_read(world) == [newer]  # newest first; the listing stopped there
    assert result.waits == {} and docs.items == []


def test_a_rule_saved_during_the_turn_reaches_a_day_at_its_next_listing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a rule read again mid-turn drops part of a channel-day at its write (a
    day's write is judged on its day-level meta), or the next listings do not drop the
    author once the rule is an hour old."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [
        _msg(day, "from ana"),
        _msg(day + timedelta(minutes=1), "from ben", BEN),
    ]
    kind, value, keys = parse_rule("slack", "participant", {"slack_user_id": BEN}, "")
    saved = RuleSet((Rule("r_1", kind, value, keys, "", "", world.now[0]),), kind="slack")

    async def version(src: Any) -> int:
        return 1

    async def rules_of(src: Any) -> RuleSet:
        return saved

    monkeypatch.setattr(source_gate.source_rules, "rules_version", version)
    monkeypatch.setattr(source_gate.source_rules, "rules_of", rules_of)
    _turn(world, src, monkeypatch)
    ((_, item, _),) = docs.items
    assert item.meta.item_rules_only and "from ben" in item.text
    assert world.gates[-1].rules is saved  # read again before the write
    world.rules = saved
    world.advance(900)
    young = _turn(world, src, monkeypatch)
    assert len(docs.items) == 1 and young.skipped >= 1  # the rule's hour is not over
    world.advance(3600)
    _turn(world, src, monkeypatch)
    assert "from ben" not in docs.items[-1][1].text and "from ana" in docs.items[-1][1].text


def test_a_day_whose_every_message_a_rule_drops_is_removed_for_that_rule(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a stored day a rule empties is removed under another cause or with no
    rule id, or a day Loom never held is removed or written."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [
        _msg(day, "from ben", BEN),
        _msg(day + timedelta(minutes=1), "again", BEN),
    ]
    _turn(world, src, monkeypatch)
    before = day - timedelta(days=1)
    world.slack.messages[DESIGN].append(_msg(before, "new, never held", BEN))
    _rule(world, "r_7", "participant", {"slack_user_id": BEN}, age_s=3700)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("rule", [_day_uri(DESIGN, day)])]
    assert docs.removal_rules == ["r_7"]
    assert len(docs.items) == 1  # neither day written again


def test_a_day_whose_kept_messages_did_not_change_is_skipped_until_its_rule_goes(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the listing key is taken before the drops (an unchanged kept set then
    costs a name lookup or a write), or a cancelled rule does not let the message back."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [
        _msg(day, "from ana"),
        _msg(day + timedelta(minutes=1), "from ben", BEN),
    ]
    _rule(world, "r_1", "participant", {"slack_user_id": BEN}, age_s=60)
    _turn(world, src, monkeypatch)
    ((_, item, _),) = docs.items
    assert "from ben" not in item.text  # a message the copy cannot hold: dropped at once
    source_sync_slack._CACHE.clear()
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(docs.items) == 1 and "users.info" not in world.slack.methods()
    world.rules = None  # cancelled within the hour
    world.advance(3600)
    _turn(world, src, monkeypatch)
    assert "from ben" in docs.items[-1][1].text


def test_a_day_counts_a_rule_its_messages_leave_undecided_only_when_written(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a channel-day listed again unchanged counts its messages against a rule
    they cannot be judged by, or a written one does not."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [_msg(day, "from ben", BEN)]  # Ben shows no email
    _rule(world, "r_1", "participant", {"email": "c@x.io"}, age_s=7200)
    _turn(world, src, monkeypatch)
    assert len(docs.items) == 1 and world.gates[-1].unchecked_now == {"r_1": 1}
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(docs.items) == 1 and world.gates[-1].unchecked_now == {}


def test_a_day_waits_when_a_name_an_email_rule_compares_cannot_be_read(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    world.slack.messages[DESIGN] = [_msg(day, "from ana"), _msg(day + timedelta(minutes=1), "b")]
    _rule(world, "r_1", "participant", {"email": "c@x.io"}, age_s=7200)
    world.slack.queue("users.info", httpx.Response(503, json={"ok": False}))
    result = _turn(world, src, monkeypatch)
    assert docs.items == []
    assert result.waits[f"{DESIGN}/day/{day.date().isoformat()}"][2] == "participants_unreadable"


def test_a_document_rule_drops_a_stored_message_with_no_pending_hour(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when "Delete for good now" (a `document` rule) waits the hour another rule
    waits before it leaves a message the stored day holds."""
    src = _added(world)
    day = world.now[0] - timedelta(hours=3)
    gone = _msg(day + timedelta(minutes=1), "delete me", BEN)
    world.slack.messages[DESIGN] = [_msg(day, "from ana"), gone]
    _turn(world, src, monkeypatch)
    _rule(world, "r_1", "document", {"address": _thread_uri(DESIGN, gone["ts"])}, age_s=60)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert len(docs.items) == 2 and "delete me" not in docs.items[-1][1].text


@pytest.mark.parametrize("moved", [True, False])
def test_a_day_past_retention_is_kept_out_whole_with_no_message_checked(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch, moved: bool
) -> None:
    """Fails when a day past retention is judged per message, written, or handed on as
    stale while its copy is at the listed revision."""
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    spy = _Spy(monkeypatch)
    day = slack_domain.day_start((world.now[0] - timedelta(days=30)).date())
    world.slack.messages[DESIGN] = [
        _msg(day + timedelta(hours=1), "old"),
        _msg(day + timedelta(hours=2), "older", BEN),
    ]
    fid = f"{DESIGN}/day/{day.date().isoformat()}"
    _stored_at(docs, _day_uri(DESIGN, day), fid, day + timedelta(hours=1 if moved else 2))
    _turn(world, src, monkeypatch)
    assert docs.items == []
    ((reason, prior),) = [(r, p) for r, i, p in spy.kept if i == fid]
    assert reason == "retention" and (prior is not None) is moved
    messages = {f"{DESIGN}/{m['ts']}" for m in world.slack.messages[DESIGN]}
    assert not messages & {i for i, _, _ in spy.checks}


def test_the_rotation_keeps_out_a_copy_past_retention_with_no_request(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the reply rotation reads a thread past retention, records it, or counts
    a rule against it."""
    src = _added(world, backfill_days=90)
    world.set_controls(src, retention_days=30)
    old = world.now[0] - timedelta(days=40)
    ts = _thread(world, DESIGN, old, [old + timedelta(hours=1)])
    world.slack.messages[DESIGN] = []  # not listed: only the rotation reaches it
    _stored_at(docs, _thread_uri(DESIGN, ts), f"{DESIGN}/{ts}", old + timedelta(hours=1))
    _rule(world, "r_1", "participant", {"email": "c@x.io"}, age_s=7200)
    _turn(world, src, monkeypatch)
    gate = world.gates[-1]
    assert _replies_read(world) == []
    assert gate.kept_now == {} and gate.unchecked_now == {}


def test_a_thread_the_rotation_rewrites_counts_a_rule_it_cannot_judge(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rotation's check before a re-read hides the thread from the count
    of the check after it, or a re-read that changes nothing is counted."""
    src = _added(world, backfill_days=60)
    start = world.now[0] - timedelta(days=20)
    edited = _thread(world, DESIGN, start, [start + timedelta(hours=1)])
    kept = _thread(world, DESIGN, start + timedelta(hours=2), [start + timedelta(hours=3)])
    for ts in (edited, kept):  # no email the rule could compare
        world.slack.threads[(DESIGN, ts)][0]["user"] = BEN
    _turn(world, src, monkeypatch)
    world.slack.messages[DESIGN] = []  # the listing no longer shows them
    world.slack.threads[(DESIGN, edited)][1]["text"] = "reply 0, edited"
    _rule(world, "r_1", "participant", {"email": "c@x.io"}, age_s=7200)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert sorted(_replies_read(world)) == sorted([edited, kept])
    assert docs.written()[-1] == _thread_uri(DESIGN, edited) and len(docs.items) == 3
    assert world.gates[-1].unchecked_now == {"r_1": 1}


# ---- what retention leaves unread -------------------------------------------------------


def test_a_thread_loom_never_held_below_the_cut_off_costs_no_request(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the walk or the retention-returns probe reads a thread started before
    the cut-off that Loom never stored and never removed, whatever its new replies."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30)
    start = world.now[0] - timedelta(days=100)
    ts = _thread(world, DESIGN, start, [world.now[0] - timedelta(hours=1)])
    _removed_days(monkeypatch, [])
    _turn(world, src, monkeypatch)
    assert docs.items == [] and _replies_read(world) == []
    oldest = [r.url.params["oldest"] for r in _requests_of(world, "conversations.history")]
    assert ts not in oldest


def test_a_cut_walk_checks_the_stored_threads_below_the_last_one_it_checked(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the parent checks below the cut-off start over after a cut, or skip
    one."""
    src = _added(world, backfill_days=200)
    world.set_controls(src, retention_days=30)
    start = world.now[0] - timedelta(days=100)
    stored = [
        _thread(world, DESIGN, start + timedelta(hours=h), [world.now[0] - timedelta(days=2)])
        for h in range(3)
    ]
    for ts in stored:
        _stored_at(
            docs, _thread_uri(DESIGN, ts), f"{DESIGN}/{ts}", world.now[0] - timedelta(days=2)
        )
    checked: list[str] = []
    check = source_sync_slack._check_thread

    async def counted(t: Any, cid: str, ts: str, copy: dict[str, str]) -> str:
        checked.append(ts)
        why = await check(t, cid, ts, copy)
        if len(checked) == 2:
            t.stopped = True  # the pass's bound, reached after the second check
        return why

    monkeypatch.setattr(source_sync_slack, "_check_thread", counted)
    _turn(world, src, monkeypatch)
    assert checked == [stored[2], stored[1]]  # newest first
    monkeypatch.setattr(source_sync_slack, "_check_thread", check)
    world.advance(900)
    _turn(world, src, monkeypatch)
    alone = [
        r.url.params["oldest"]
        for r in _requests_of(world, "conversations.history")
        if r.url.params.get("limit") == "1"
    ]
    assert alone == [stored[0]]


def test_a_returns_round_reads_no_day_it_may_not(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the probe reads a day below the channel's read floor or of a channel
    that is not readable, or writes a returned parent that carries the opt-out
    reaction."""
    links = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP)]
    src = _added(world, links=links, backfill_days=60)
    world.set_controls(src, retention_days=30, optout_reaction=REACTION)
    _with_reactions(world)
    world.slack.channel(LEADERSHIP, "leadership", member=False)  # the app was removed
    below = (world.now[0] - timedelta(days=80)).date()  # under the 60-day read floor
    inside = world.now[0] - timedelta(days=40)
    opted = _thread(world, DESIGN, inside, [inside + timedelta(hours=1), world.now[0]])
    _reacted(world.slack.threads[(DESIGN, opted)][0])
    _removed_days(
        monkeypatch, [(DESIGN, below), (DESIGN, inside.date()), (LEADERSHIP, inside.date())]
    )
    _turn(world, src, monkeypatch)
    probed = {
        (r.url.params["channel"], r.url.params["oldest"])
        for r in _requests_of(world, "conversations.history")
        if r.url.params.get("inclusive") == "true" and r.url.params.get("limit") != "1"
    }
    assert probed == {(DESIGN, _ts(slack_domain.day_start(inside.date())))}
    assert docs.items == [] and _replies_read(world) == []


def test_a_round_of_2400_days_reads_4_a_turn_at_900_seconds() -> None:
    t: Any = SimpleNamespace(now=T0, gap_s=900.0)
    r = {"after": "", "started": slack_domain.iso_second(t.now), "prev_started": ""}
    assert source_sync_slack._returns_quota(t, r, 2400) == 4
    # A round behind its target reads more each turn, at most RETURNS_PER_TURN.
    r["started"] = slack_domain.iso_second(t.now - timedelta(days=6, hours=23))
    assert source_sync_slack._returns_quota(t, r, 2400) == source_sync_slack.RETURNS_PER_TURN
