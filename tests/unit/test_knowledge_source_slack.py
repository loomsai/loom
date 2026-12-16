"""A `slack` source: its items and links, the add and its attestation, the probe of every
channel, the notice to channel members, update, check, rotate, list, and the sync turn
that checks the token and each channel, over the in-memory registry of the source ops'
tests and a fake Slack (`tests.unit.slack_fake`)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.auth import machines
from server.code.app.index.pass_budget import PassBudget
from server.core.errors import LoomServerError, ValidationError
from server.core.hashing import sha256_text
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceCheckInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceRotateInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import (
    slack_sources,
    source_exclusions,
    source_probes,
    source_sync,
    source_sync_slack,
)
from server.knowledge.app import sources as app
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain import sources as domain
from server.knowledge.domain.legal_holds import HeldSet, held_set_of
from server.knowledge.domain.source_links import parse_links, slack_link_addresses
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import sources as store
from tests.unit.slack_fake import OTHER_TOKEN, SCOPES, TEAM, TOKEN, FakeSlack, refused
from tests.unit.test_knowledge_sources import NS, ORG, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
DESIGN, LEADERSHIP, RANDOM = "C0123ABCD", "C0123ABCE", "C0123ABCF"
LINK = f"https://acme.slack.com/archives/{DESIGN}"
T0 = datetime(2026, 12, 13, 10, 0, tzinfo=UTC)
TITLE = "Engineering"
# The probe the source ops' fixture replaces with a stub: a slack source's is real here.
REAL_PROBE = source_probes.probe


class _World(SimpleNamespace):
    slack: FakeSlack
    store: _Store
    fleet: dict[str, Any]
    titles: list[str]
    # What the sync turn reads as now: a day after the add, moved by a test.
    now: list[datetime]

    def advance(self, seconds: float) -> None:
        self.now[0] += timedelta(seconds=seconds)
        self.slack.now += seconds


@pytest.fixture
def world(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> _World:
    api = FakeSlack().install(monkeypatch)
    api.channel(DESIGN, "design")
    api.channel(LEADERSHIP, "leadership")
    api.channel(RANDOM, "random")
    monkeypatch.setattr(source_probes, "probe", REAL_PROBE)
    monkeypatch.setattr(slack_sources, "store", fake)
    monkeypatch.setattr(source_sync_slack, "store", fake)
    monkeypatch.setattr(app, "utc_now", lambda: T0)
    monkeypatch.setattr(slack_sources, "utc_now", lambda: T0)
    now = [T0 + timedelta(days=1)]
    monkeypatch.setattr(source_sync_slack, "utc_now", lambda: now[0])
    slack_sources._CONFIG_LOST.clear()  # each test logs a lost config once
    fleet: dict[str, Any] = {"ready": True, "asked": []}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        fleet["asked"].append(migration)
        return bool(fleet["ready"]) or migration < domain.SLACK_SOURCE_MIGRATION

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    titles = [TITLE]

    async def _title(org: str, namespace: str) -> str:
        if not titles:
            raise RuntimeError("the directory did not answer")
        return titles[0]

    monkeypatch.setattr("server.identity.app.namespace.namespace_title", _title)

    async def _no_copies(org: str, namespace: str, tag: str) -> list[dict[str, str]]:
        return []

    fake.every_copy = _no_copies  # type: ignore[attr-defined]

    async def _no_holds(org: str, namespace: str) -> HeldSet:
        return held_set_of([])

    async def _no_exclusions(src: KnowledgeSource) -> tuple[()]:
        return ()

    monkeypatch.setattr(source_sync_slack.legal_holds, "held_set", _no_holds)
    monkeypatch.setattr(source_exclusions, "held", _no_exclusions)
    return _World(slack=api, store=fake, fleet=fleet, titles=titles, now=now)


def _add(**kw: Any) -> KnowledgeSourceAddInput:
    body: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "eng-slack",
        "kind": "slack",
        "links": [LINK],
        "credential": TOKEN,
        "members_notified": True,
    }
    return KnowledgeSourceAddInput(**(body | kw))


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="eng-slack", **kw)


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value.to_detail()


def _stored(world: _World) -> KnowledgeSource:
    return world.store.rows[(ORG, NS, "eng-slack")]


def _detail(world: _World) -> dict[str, Any]:
    return json.loads(world.store.states["eng-slack"]["detail"])


def _added(world: _World, **kw: Any) -> KnowledgeSource:
    asyncio.run(app.handle_knowledge_source_add(_add(**kw)))
    world.slack.requests.clear()
    return _stored(world)


def _notice(backfill_days: int = 30, mining: bool = True) -> str:
    return slack_domain.notice_text(
        backfill_days=backfill_days, namespace_title=TITLE, mining=mining
    )


def _repos(monkeypatch: pytest.MonkeyPatch, known: dict[str, str]) -> None:
    """The repositories the caller can read, by the reference given: their ids."""

    async def _readable(org: str, ref: str) -> SimpleNamespace | None:
        return SimpleNamespace(repo_id=known[ref]) if ref in known else None

    monkeypatch.setattr(app, "readable_repo", _readable)


# ---- the gate, items, links ---------------------------------------------------------


def test_the_slack_gate_names_its_migration_file() -> None:
    names = [p.name for p in MIGRATIONS.glob("*_slack_source_gate.sql")]
    assert names == [f"{domain.SLACK_SOURCE_MIGRATION:03d}_slack_source_gate.sql"]


def test_a_channel_item_is_upper_cased_and_a_listed_read_from_dropped() -> None:
    assert domain.parse_items("slack", [{"type": "channel", "id": " c0123abcd "}]) == [
        {"type": "channel", "id": DESIGN}
    ]
    listed = {"type": "channel", "id": DESIGN, "read_from": T0.isoformat()}
    assert domain.parse_items("slack", [listed]) == [{"type": "channel", "id": DESIGN}]
    for wrong in ("G0123ABCD", "D0123ABCD", "x"):
        with pytest.raises(ValidationError, match="not a public channel id"):
            domain.parse_items("slack", [{"type": "channel", "id": wrong}])
    with pytest.raises(ValidationError):
        domain.parse_items("slack", [{"type": "channel", "id": DESIGN, "name": "design"}])


def test_channel_links_are_read_and_others_say_why_not() -> None:
    links = [LINK, f"https://app.slack.com/client/T01/{DESIGN.lower()}"]
    assert [p.item for p in parse_links(links)] == [{"type": "channel", "id": DESIGN}] * 2
    unread = {
        f"{LINK}/p1733234567000100": "a message link",
        "https://acme.slack.com/archives/D0123ABCD": "a direct message is never read",
        "https://acme.slack.com/archives/G0123ABCD": "a private channel is never read",
        f"https://example.com/archives/{DESIGN}": "not a store a source reads",
        "https://acme.slack.com/team/U0123ABCD": "not a channel link",
    }
    for link, why in unread.items():
        [parsed] = parse_links([link])
        assert why in parsed.unreadable, link


def test_a_message_permalink_names_its_thread_then_its_day() -> None:
    link = f"{LINK}/p1733234567000100"
    assert slack_link_addresses(link, TEAM) == (
        f"slack://{TEAM}/{DESIGN}/1733234567.000100",
        f"slack://{TEAM}/{DESIGN}/day/2024-12-03",
    )
    reply = f"{LINK}/p1733234600000200?thread_ts=1733234567.000100&cid={DESIGN}"
    assert slack_link_addresses(reply, TEAM)[0] == f"slack://{TEAM}/{DESIGN}/1733234567.000100"
    last = f"{LINK}/p1733270399999999"  # 23:59:59.999999 UTC
    assert slack_link_addresses(last, TEAM)[1].endswith("/day/2024-12-03")
    for wrong, team in (
        (LINK, TEAM),
        ("https://acme.slack.com/archives/D0123ABCD/p1733234567000100", TEAM),
        (f"https://example.com/archives/{DESIGN}/p1733234567000100", TEAM),
        (link, "x"),
        (f"https://app.slack.com/client/T9999999/{DESIGN}", TEAM),
    ):
        assert slack_link_addresses(wrong, team) == (), wrong


def test_a_message_time_is_read_exactly() -> None:
    at = slack_domain.parse_ts("1733234567.000100")
    assert at == datetime(2024, 12, 3, 14, 2, 47, 100, tzinfo=UTC)
    assert slack_domain.ts_of(at) == "1733234567.000100"
    assert slack_domain.parse_ts("1733234567.1") is None


# ---- the notice -----------------------------------------------------------------------


def test_the_notice_says_what_loom_reads_who_sees_it_and_how_to_be_left_out() -> None:
    assert slack_domain.notice_text(
        backfill_days=30,
        namespace_title=TITLE,
        retention_days=90,
        optout_reaction="no_entry_sign",
        mining=True,
    ) == (
        "Loom now reads the public messages of this channel, including threads started in "
        "the 30 days before today, so that people and agents with access to Engineering in "
        "Loom can search and cite them. A language model reads them to find decisions. Loom "
        "keeps a thread for 90 days after its last message, and removes any message deleted "
        "here. To exclude a thread from Loom, add the :no_entry_sign: reaction to its first "
        "message. To have a thread excluded or your words removed, reply to the person who "
        "posted this."
    )


def test_each_variant_of_the_notice_drops_or_words_its_sentence() -> None:
    from_now = _notice(backfill_days=0)
    assert "posted from now on" in from_now and "days before" not in from_now
    assert "the day before today" in _notice(backfill_days=1)
    assert "language model" not in _notice(mining=False)
    plain = _notice()
    assert "while they are in Slack" in plain and "reaction" not in plain
    for text in (from_now, plain, _notice(mining=False)):
        assert "[" not in text and "{" not in text


def test_the_notice_names_the_namespace_by_its_title_else_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.identity.app import namespace

    labels: dict[str, dict[str, str]] = {}

    async def _labels(org: str, namespaces: list[str]) -> dict[str, dict[str, str]]:
        return labels

    monkeypatch.setattr(namespace.namespaces_repo, "labels", _labels)
    assert asyncio.run(namespace.namespace_title(ORG, NS)) == NS
    labels[NS] = {"title": TITLE, "description": ""}
    assert asyncio.run(namespace.namespace_title(ORG, NS)) == TITLE


# ---- add --------------------------------------------------------------------------------


def test_a_real_add_without_the_attestation_answers_the_notice_and_asks_slack_nothing(
    world: _World,
) -> None:
    detail = _refusal(app.handle_knowledge_source_add(_add(members_notified=False)))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "members_not_notified")
    assert detail["notice"] == _notice()
    assert world.store.rows == {} and world.slack.requests == []


def test_a_dry_run_probes_every_channel_and_answers_the_notice(world: _World) -> None:
    world.slack.scopes = "channels:history,channels:read,users:read"
    links = [LINK, f"https://acme.slack.com/archives/{LEADERSHIP}"]
    out = asyncio.run(
        app.handle_knowledge_source_add(_add(links=links, members_notified=False, dry_run=True))
    )
    assert out.dry_run and world.store.rows == {} and world.store.states == {}
    assert [(c.id, c.name, c.status, c.read_from) for c in out.channels] == [
        (DESIGN, "design", "ok", ""),
        (LEADERSHIP, "leadership", "ok", ""),
    ]
    assert (out.probe.participants, out.probe.missing_scope) == ("unavailable", "users:read.email")
    assert out.probe.sample == [] and out.probe.documents == 0
    assert (out.notice, out.backfill_days) == (_notice(), 30)


def test_an_unread_title_answers_no_notice(world: _World) -> None:
    world.titles.clear()
    detail = _refusal(app.handle_knowledge_source_add(_add(members_notified=False)))
    assert detail["reason"] == "members_not_notified" and detail["notice"] == ""


def test_an_attested_add_whose_notice_cannot_be_built_writes_nothing(world: _World) -> None:
    world.titles.clear()
    detail = _refusal(app.handle_knowledge_source_add(_add()))
    assert detail["code"] == "BACKEND_UNAVAILABLE" and "namespace title" in detail["message"]
    assert world.store.rows == {} and world.store.states == {}


def test_an_add_stores_and_answers_a_readable_repo(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repos(monkeypatch, {"acme/api": "r-api"})
    out = asyncio.run(app.handle_knowledge_source_add(_add(repo="acme/api")))
    assert out.repo == "r-api" and _stored(world).repo == "r-api"


def test_an_add_naming_an_unknown_repo_asks_slack_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repos(monkeypatch, {})
    detail = _refusal(app.handle_knowledge_source_add(_add(repo="acme/private")))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "repository_unknown")
    assert world.slack.requests == [] and world.store.rows == {}


def test_an_add_waits_for_every_process_to_know_the_kind(world: _World) -> None:
    world.fleet["ready"] = False
    detail = _refusal(app.handle_knowledge_source_add(_add()))
    assert (detail["code"], detail["retry_after_s"]) == ("OVERLOADED", 30)
    assert world.slack.requests == [] and world.store.rows == {}


def test_every_channel_that_cannot_be_read_is_named(world: _World) -> None:
    world.slack.channel(LEADERSHIP, "leadership", private=True)
    world.slack.channel(RANDOM, "random", external=True)
    links = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP, RANDOM)]
    detail = _refusal(app.handle_knowledge_source_add(_add(links=links)))
    assert (detail["code"], detail["reason"], detail["bot_name"]) == (
        "SOURCE_UNREACHABLE",
        "channel_private",
        "loom",
    )
    assert detail["channels"] == [
        {"id": LEADERSHIP, "name": "", "reason": "channel_private"},
        {"id": RANDOM, "name": "random", "reason": "channel_external"},
    ]
    assert "Loom reads public channels only" in detail["message"]
    assert world.store.rows == {}


@pytest.mark.parametrize(
    ("change", "code", "reason"),
    [
        ({"archived": True}, "SOURCE_UNREACHABLE", "archived"),
        ({"member": False}, "SOURCE_UNREACHABLE", "not_in_channel"),
        ({"enterprise": True}, "CREDENTIAL_REFUSED", "org_install"),
        ({"credential": f"xoxe.{TOKEN}"}, "CREDENTIAL_REFUSED", "rotating_token"),
    ],
)
def test_an_archived_channel_an_org_install_and_a_rotating_token_are_refused(
    world: _World, change: dict[str, Any], code: str, reason: str
) -> None:
    if "enterprise" in change:
        world.slack.enterprise = True
    elif "credential" not in change:
        world.slack.channel(DESIGN, "design", **change)
    kw = {"credential": change["credential"]} if "credential" in change else {}
    detail = _refusal(app.handle_knowledge_source_add(_add(**kw)))
    assert (detail["code"], detail["reason"]) == (code, reason)


def test_an_add_stamps_each_channel_and_starts_its_entries(world: _World) -> None:
    links = [LINK, f"https://acme.slack.com/archives/{LEADERSHIP}"]
    out = asyncio.run(app.handle_knowledge_source_add(_add(links=links, backfill_days=7)))
    stamp = T0.isoformat()
    assert out.items == [
        {"type": "channel", "id": DESIGN, "read_from": stamp},
        {"type": "channel", "id": LEADERSHIP, "read_from": stamp},
    ]
    assert [(c.name, c.status, c.read_from) for c in out.channels] == [
        ("design", "ok", stamp),
        ("leadership", "ok", stamp),
    ]
    assert (out.backfill_days, out.notice) == (7, _notice(backfill_days=7))
    src = _stored(world)
    assert src.config == {"backfill_days": 7, "team_id": TEAM} and src.items == out.items
    detail = _detail(world)
    assert detail["slack_config"] == {"team_id": TEAM, "backfill_days": 7}
    assert detail["slack_channels"][DESIGN] == slack_domain.channel_entry(
        read_from=stamp, name="design"
    )
    assert detail["slack_channels"][DESIGN]["status"] == "ok"


def test_a_slack_row_is_stored_with_no_legacy_kind_and_read_back_whole(world: _World) -> None:
    src = _added(world)
    columns = store._raw_columns(src)
    assert (columns["kind"], columns["source_kind"]) == ("", "slack")
    assert json.loads(columns["config_json"]) == {"backfill_days": 30, "team_id": TEAM}
    assert src.secret_enc and not src.credential_enc
    row = {
        "org": ORG,
        "namespace": NS,
        "name": src.name,
        "source_id": src.source_id,
        "secret_enc": src.secret_enc,
        "credential_mode": "shared",
        "created_by": src.created_by,
        "active": 1,
        **columns,
    }
    back = store._source(row)
    for f in ("kind", "config", "items", "secret_enc", "credential_mode", "mine_decisions"):
        assert getattr(back, f) == getattr(src, f), f
    rule = app._access_rule(back, items_shown=True)
    assert (rule.reader_policy, rule.stores_copy) == (domain.POLICY_COLLECTION_WIDE, True)


@pytest.mark.parametrize(
    ("kw", "message"),
    [
        ({"links": None, "config": {"channels": [DESIGN]}}, "not config"),
        ({"include": ["docs"]}, "a gdrive source's option"),
        ({"credential_mode": "connected"}, "a shared credential"),
        (
            {"links": [f"https://acme.slack.com/archives/C{n:08d}" for n in range(51)]},
            "at most 50",
        ),
    ],
)
def test_an_add_with_options_a_slack_source_has_not_is_refused(
    world: _World, kw: dict[str, Any], message: str
) -> None:
    detail = _refusal(app.handle_knowledge_source_add(_add(**kw)))
    assert message in detail["message"] and world.slack.requests == []


def test_backfill_days_is_bounded_on_the_wire() -> None:
    with pytest.raises(ValueError):
        _add(backfill_days=366)


def test_another_kind_takes_neither_slack_option(world: _World) -> None:
    detail = _refusal(
        app.handle_knowledge_source_add(
            _add(kind="gdrive", links=None, config={"folder_ids": ["1AbCdEfGhIjKlMnOp"]})
        )
    )
    assert "a slack source's options" in detail["message"]


def test_the_add_audit_row_records_the_attestation_and_the_notice_s_hash(world: _World) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add()))
    subject = app.source_add_audit_subject(_add(), out.model_dump())
    assert subject["members_notified"] is True and subject["backfill_days"] == 30
    assert subject["notice_sha256"] == sha256_text(_notice())
    assert TOKEN not in json.dumps(subject) and _notice() not in json.dumps(subject)


def test_a_dry_run_with_no_notice_records_no_notice_hash(world: _World) -> None:
    """Fails when the add audit row hashes the '' notice of a dry run whose namespace title
    was not read: a recorded hash must name a text the caller was shown."""
    world.titles.clear()
    body = _add(dry_run=True)
    out = asyncio.run(app.handle_knowledge_source_add(body))
    assert out.notice == ""
    subject = app.source_add_audit_subject(body, out.model_dump())
    assert subject["members_notified"] is True and "notice_sha256" not in subject


# ---- update -----------------------------------------------------------------------------


def test_an_update_adding_a_channel_without_the_attestation_answers_the_notice(
    world: _World,
) -> None:
    _added(world)
    before = dict(world.store.states)
    link = f"https://acme.slack.com/archives/{LEADERSHIP}"
    detail = _refusal(app.handle_knowledge_source_update(_update(add_links=[link])))
    assert (detail["code"], detail["reason"], detail["notice"]) == (
        "BAD_CONFIG",
        "members_not_notified",
        _notice(),
    )
    assert detail["channels"] == [{"id": LEADERSHIP, "name": "leadership", "status": "ok"}]
    assert world.slack.methods() == ["auth.test", "conversations.info"]
    assert len(_stored(world).items) == 1 and world.store.states == before


def test_an_update_naming_only_held_channels_without_the_attestation_writes_nothing(
    world: _World,
) -> None:
    """Fails when the update's check, sent with a switch, writes the switch because every
    channel it names is one the source holds."""
    src = _added(world)
    before = dict(world.store.states)
    body = _update(add_links=[LINK], mine_decisions=False)
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert (detail["reason"], detail["notice"]) == ("members_not_notified", _notice(mining=False))
    assert detail["channels"] == [] and world.slack.requests == []
    assert _stored(world) == src and world.store.states == before


def test_an_update_adding_a_private_channel_names_it_first(world: _World) -> None:
    _added(world)
    world.slack.channel(LEADERSHIP, "leadership", private=True)
    link = f"https://acme.slack.com/archives/{LEADERSHIP}"
    detail = _refusal(app.handle_knowledge_source_update(_update(add_links=[link])))
    assert (detail["code"], detail["reason"]) == ("SOURCE_UNREACHABLE", "channel_private")


def test_an_attested_update_probes_the_new_channel_only_and_keeps_the_held_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = _added(world).items[0]
    later = T0 + timedelta(days=2)
    monkeypatch.setattr(slack_sources, "utc_now", lambda: later)
    link = f"https://acme.slack.com/archives/{LEADERSHIP}"
    out = asyncio.run(
        app.handle_knowledge_source_update(_update(add_links=[link], members_notified=True))
    )
    assert world.slack.methods() == ["auth.test", "conversations.info"]
    assert world.slack.requests[1].url.params["channel"] == LEADERSHIP
    assert out.items == [
        held,
        {"type": "channel", "id": LEADERSHIP, "read_from": later.isoformat()},
    ]
    assert out.notice == _notice() and [c.name for c in out.channels] == ["design", "leadership"]
    assert set(_detail(world)["slack_channels"]) == {DESIGN, LEADERSHIP}
    assert _detail(world)["requested_at"]
    subject = app.source_update_audit_subject(
        _update(add_links=[link], members_notified=True), out.model_dump()
    )
    assert subject["members_notified"] is True
    assert subject["notice_sha256"] == sha256_text(_notice())


def test_an_attested_update_whose_notice_cannot_be_built_writes_nothing(world: _World) -> None:
    src = _added(world)
    before = dict(world.store.states)
    world.titles.clear()
    link = f"https://acme.slack.com/archives/{LEADERSHIP}"
    body = _update(add_links=[link], members_notified=True)
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert detail["code"] == "BACKEND_UNAVAILABLE"
    assert _stored(world) == src and world.store.states == before


def test_an_update_of_the_repo_alone_probes_nothing_and_starts_no_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repos(monkeypatch, {"acme/api": "r-api"})
    src = _added(world)
    before = dict(world.store.states)
    out = asyncio.run(app.handle_knowledge_source_update(_update(repo="acme/api")))
    assert out.repo == "r-api" and _stored(world).repo == "r-api"
    assert _stored(world).items == src.items and world.slack.requests == []
    assert world.store.states == before
    out = asyncio.run(app.handle_knowledge_source_update(_update(repo="")))
    assert out.repo == "" and _stored(world).repo == ""


def test_an_update_to_the_repo_the_source_has_writes_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repos(monkeypatch, {"acme/api": "r-api"})
    src = _added(world, repo="acme/api")
    before = dict(world.store.states)
    inserted: list[KnowledgeSource] = []

    async def _insert(row: KnowledgeSource) -> None:
        inserted.append(row)

    monkeypatch.setattr(world.store, "insert_source", _insert)
    out = asyncio.run(app.handle_knowledge_source_update(_update(repo="acme/api")))
    assert out.repo == "r-api" and inserted == []
    assert _stored(world) == src and world.store.states == before


def test_an_update_naming_an_unknown_repo_asks_slack_nothing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repos(monkeypatch, {})
    src = _added(world)
    link = f"https://acme.slack.com/archives/{LEADERSHIP}"
    body = _update(add_links=[link], repo="acme/private", members_notified=True)
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "repository_unknown")
    assert world.slack.requests == [] and _stored(world) == src


def test_an_update_of_the_repo_and_a_channel_makes_both(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _repos(monkeypatch, {"acme/api": "r-api"})
    _added(world)
    link = f"https://acme.slack.com/archives/{LEADERSHIP}"
    body = _update(add_links=[link], repo="acme/api", members_notified=True)
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.repo == "r-api" and [i["id"] for i in out.items] == [DESIGN, LEADERSHIP]
    assert _stored(world).repo == "r-api" and _detail(world)["requested_at"]


def test_an_update_writes_back_a_config_an_older_build_lost(world: _World) -> None:
    src = _added(world)
    world.store.rows[(ORG, NS, "eng-slack")] = dataclasses.replace(src, config={})
    detail = _detail(world) | {"slack_config": {"team_id": TEAM, "backfill_days": 90}}
    world.store.states["eng-slack"]["detail"] = json.dumps(detail)
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert _stored(world).config == {"backfill_days": 90, "team_id": TEAM}
    assert out.notice == _notice(backfill_days=90, mining=False)


def test_a_channel_is_removed_as_list_answers_it(world: _World) -> None:
    links = [LINK, f"https://acme.slack.com/archives/{LEADERSHIP}"]
    src = _added(world, links=links)
    listed = src.items[1]
    out = asyncio.run(app.handle_knowledge_source_update(_update(remove_items=[listed])))
    assert out.removed == [listed] and [i["id"] for i in out.items] == [DESIGN]
    assert world.slack.requests == []


def test_removing_the_last_channel_is_refused(world: _World) -> None:
    _added(world)
    detail = _refusal(app.handle_knowledge_source_update(_update(remove_links=[LINK])))
    assert "removes every channel" in detail["message"]


def test_read_again_checks_the_channel_first_and_writes_nothing_without_the_attestation(
    world: _World,
) -> None:
    _added(world)
    before = dict(world.store.states)
    detail = _refusal(app.handle_knowledge_source_update(_update(read_again=[DESIGN.lower()])))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "members_not_notified")
    assert detail["channels"] == [{"id": DESIGN, "name": "design", "status": "ok"}]
    assert world.slack.methods() == ["auth.test", "conversations.info"]
    assert world.store.states == before


def test_read_again_restarts_the_channel_from_now_keeping_when_it_stopped(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _added(world)
    stopped = (T0 + timedelta(hours=1)).isoformat()
    entry = slack_domain.channel_entry(
        read_from=T0.isoformat(),
        name="design",
        status="channel_private",
        stopped_at=stopped,
        walked_at=stopped,
        removal="done",
    )
    world.store.states["eng-slack"]["detail"] = json.dumps({"slack_channels": {DESIGN: entry}})
    later = T0 + timedelta(days=3)
    monkeypatch.setattr(slack_sources, "utc_now", lambda: later)
    # Sent padded and lower-cased: read again, and recorded, as the id the source holds.
    body = _update(read_again=[f" {DESIGN.lower()} ", DESIGN], members_notified=True)
    out = asyncio.run(app.handle_knowledge_source_update(body))
    assert out.items == [{"type": "channel", "id": DESIGN, "read_from": later.isoformat()}]
    assert out.added == [] and [(c.id, c.status) for c in out.channels] == [(DESIGN, "ok")]
    stored = _detail(world)
    assert stored["slack_channels"][DESIGN] == slack_domain.channel_entry(
        read_from=later.isoformat(), name="design", stopped_at=stopped
    )
    assert stored["requested_at"] and not stored.get("full")
    subject = app.source_update_audit_subject(body, out.model_dump())
    assert subject["read_again"] == [DESIGN]


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"read_again": [LEADERSHIP]}, f"read_again: {LEADERSHIP} is not a channel"),
        (
            {"read_again": [DESIGN], "remove_items": [{"type": "channel", "id": DESIGN}]},
            f"read_again: {DESIGN} is also removed",
        ),
    ],
)
def test_read_again_names_only_a_channel_the_source_keeps(
    world: _World, body: dict[str, Any], message: str
) -> None:
    _added(world)
    detail = _refusal(app.handle_knowledge_source_update(_update(members_notified=True, **body)))
    assert detail["code"] == "BAD_CONFIG" and message in detail["message"]
    assert world.slack.requests == []


def test_read_again_of_a_channel_still_private_is_refused(world: _World) -> None:
    _added(world)
    world.slack.channel(DESIGN, "design", private=True)
    body = _update(read_again=[DESIGN], members_notified=True)
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert (detail["code"], detail["reason"]) == ("SOURCE_UNREACHABLE", "channel_private")


def test_an_update_naming_nothing_is_refused(world: _World) -> None:
    _added(world)
    detail = _refusal(app.handle_knowledge_source_update(_update(members_notified=True)))
    assert "name a channel to add, remove or read again" in detail["message"]


@pytest.mark.parametrize("paused", [None, True])
def test_members_notified_on_another_kind_is_refused_before_anything_else(
    fake: _Store, paused: bool | None
) -> None:
    fake.rows[(ORG, NS, "decks")] = KnowledgeSource(
        org=ORG, namespace=NS, name="decks", kind="gdrive", source_id="s1"
    )
    body = KnowledgeSourceUpdateInput(
        org=ORG, namespace=NS, name="decks", members_notified=False, paused=paused
    )
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert detail["message"] == "members_notified and read_again: options of a slack source"


def test_a_switch_alone_probes_nothing_and_writes_the_row(world: _World) -> None:
    _added(world)
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert world.slack.requests == [] and not _stored(world).mine_decisions
    assert out.notice == _notice(mining=False)


# ---- check, rotate, list ----------------------------------------------------------------


def test_check_reaches_the_source_whatever_its_channels_say(world: _World) -> None:
    _added(world, links=[LINK, f"https://acme.slack.com/archives/{LEADERSHIP}"])
    world.slack.channel(LEADERSHIP, "leadership", private=True)
    world.slack.scopes = "channels:history,channels:read,users:read"
    out = asyncio.run(
        app.handle_knowledge_source_check(
            KnowledgeSourceCheckInput(org=ORG, namespace=NS, name="eng-slack")
        )
    )
    assert out.reachable and out.summary == "2 channels, 1 readable; #C0123ABCE: private"
    assert [(c.id, c.status) for c in out.channels] == [
        (DESIGN, "ok"),
        (LEADERSHIP, "channel_private"),
    ]
    assert (out.participants, out.missing_scope) == ("unavailable", "users:read.email")


def test_rotate_refuses_another_workspace_s_token_and_ignores_channel_states(
    world: _World,
) -> None:
    _added(world)
    world.slack.tokens[OTHER_TOKEN] = (SCOPES, "T0OTHER99")
    body = KnowledgeSourceRotateInput(
        org=ORG, namespace=NS, name="eng-slack", credential=OTHER_TOKEN
    )
    detail = _refusal(app.handle_knowledge_source_rotate(body))
    assert (detail["code"], detail["reason"]) == ("CREDENTIAL_REFUSED", "other_workspace")
    world.slack.channel(DESIGN, "design", private=True)
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="eng-slack", credential=TOKEN)
    assert asyncio.run(app.handle_knowledge_source_rotate(body)).probe.channels[0].status == (
        "channel_private"
    )


def test_a_config_an_older_build_lost_is_read_from_the_sync_state(world: _World) -> None:
    src = _added(world)
    world.store.rows[(ORG, NS, "eng-slack")] = dataclasses.replace(src, config={})
    detail = _detail(world) | {"slack_config": {"team_id": TEAM, "backfill_days": 90}}
    world.store.states["eng-slack"]["detail"] = json.dumps(detail)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert listed.sources[0].backfill_days == 90
    world.slack.tokens[OTHER_TOKEN] = (SCOPES, "T0OTHER99")
    body = KnowledgeSourceRotateInput(
        org=ORG, namespace=NS, name="eng-slack", credential=OTHER_TOKEN
    )
    assert _refusal(app.handle_knowledge_source_rotate(body))["reason"] == "other_workspace"
    body = KnowledgeSourceRotateInput(org=ORG, namespace=NS, name="eng-slack", credential=TOKEN)
    asyncio.run(app.handle_knowledge_source_rotate(body))
    assert _stored(world).config == {"backfill_days": 90, "team_id": TEAM}


def test_a_config_lost_from_row_and_state_reads_nothing_before_read_from_and_is_written_back(
    world: _World, caplog: pytest.LogCaptureFixture
) -> None:
    src = _added(world)
    lost = dataclasses.replace(src, config={})
    caplog.set_level(logging.WARNING, logger="loom.knowledge.sources")
    assert slack_sources.config_of(lost, {}) == {"backfill_days": 0}
    assert slack_sources.config_of(lost, {}) == {"backfill_days": 0}
    assert sum("backfill_days unknown" in r.getMessage() for r in caplog.records) == 1
    world.store.rows[(ORG, NS, "eng-slack")] = lost
    detail = {k: v for k, v in _detail(world).items() if k != "slack_config"}
    world.store.states["eng-slack"]["detail"] = json.dumps(detail)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert (listed.sources[0].backfill_days, listed.sources[0].notice) == (0, _notice(0))
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert _stored(world).config == {"backfill_days": 0}
    assert out.notice == _notice(backfill_days=0, mining=False)


def test_list_and_inspect_answer_channels_backfill_and_notice(world: _World) -> None:
    _added(world)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    seen = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="eng-slack")
        )
    )
    for entry in (listed.sources[0], seen):
        assert [(c.id, c.name, c.status) for c in entry.channels] == [(DESIGN, "design", "ok")]
        assert (entry.backfill_days, entry.notice) == (30, _notice())
    assert TOKEN not in listed.model_dump_json() + seen.model_dump_json()


# ---- the sync turn ----------------------------------------------------------------------


def _turn(
    world: _World, src: KnowledgeSource, monkeypatch: pytest.MonkeyPatch, *, left: int = 40
) -> Any:
    monkeypatch.setattr(source_sync_slack.source_ops, "credential_of", lambda s: TOKEN)
    state = world.store.states.get(src.name) or {}
    world.slack.requests.clear()
    start = time.monotonic()
    run = source_sync.Pass(budget=PassBudget(start, start + 450.0), left=left)
    result = asyncio.run(source_sync_slack.turn(src, state, run))
    # The turn's state as `_record_turn` keeps it: its own keys and the file waits.
    detail = json.loads(state.get("detail") or "{}") | result.kind_state
    detail["file_waits"] = result.waits
    world.store.states[src.name] = {"state_value": "", "detail": json.dumps(detail)}
    return result


def test_a_turn_reads_the_app_s_channels_once_and_looks_up_only_a_missing_one(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    links = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP, RANDOM)]
    src = _added(world, links=links)
    world.slack.channel(RANDOM, "random", member=False)
    result = _turn(world, src, monkeypatch)
    assert world.slack.methods()[:3] == ["auth.test", "users.conversations", "conversations.info"]
    assert "channel" not in world.slack.requests[1].url.params
    assert world.slack.requests[2].url.params["channel"] == RANDOM
    # Only the readable channels are listed after the check.
    listed = {r.url.params["channel"] for r in world.slack.requests[3:]}
    assert listed == {DESIGN, LEADERSHIP}
    assert (result.status, result.error) == ("failed", "not_in_channel: #random")
    assert result.kind_state["slack_channels"][RANDOM]["status"] == "not_in_channel"
    assert result.kind_state["slack_config"] == {"team_id": TEAM, "backfill_days": 30}
    # A stopped channel is not asked again.
    _turn(world, src, monkeypatch)
    assert world.slack.methods()[:2] == ["auth.test", "users.conversations"]
    assert "conversations.info" not in world.slack.methods()


def test_a_quiet_turn_sends_the_stated_number_of_requests(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a quiet turn of a source of one readable channel sends more or fewer
    requests than tests/unit/source_quiet_turns.py and the page state."""
    from tests.unit.source_quiet_turns import by_name

    src = _added(world)
    assert _turn(world, src, monkeypatch).status == "ok"
    quiet = _turn(world, src, monkeypatch)
    assert quiet.status == "ok" and quiet.changed == 0
    assert len(world.slack.requests) == by_name("slack").requests


def test_a_scope_added_later_ends_the_turn_after_auth_test(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.scopes = SCOPES + ",groups:history"
    result = _turn(world, src, monkeypatch)
    assert result.status == "credential_invalid" and world.slack.methods() == ["auth.test"]


def test_a_retry_after_ends_the_turn_and_holds_the_next_until_it_passes(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=[LINK, f"https://acme.slack.com/archives/{LEADERSHIP}"])
    world.slack.channel(LEADERSHIP, "leadership", member=False)
    world.slack.queue("conversations.info", httpx.Response(429, headers={"Retry-After": "120"}))
    result = _turn(world, src, monkeypatch)
    due = world.now[0] + timedelta(seconds=120)
    assert result.status == "rate_limited"
    assert result.kind_state["next_due_at"] == due.isoformat()
    world.advance(119)
    again = _turn(world, src, monkeypatch)
    assert again.status == "rate_limited" and world.slack.requests == []
    assert again.kind_state["slack_config"] == {"team_id": TEAM, "backfill_days": 30}
    world.advance(2)
    assert _turn(world, src, monkeypatch).status == "failed"  # not_in_channel, asked again


def test_a_token_held_back_by_another_source_s_retry_after_sends_no_channel_list(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.queue("users.conversations", httpx.Response(429, headers={"Retry-After": "30"}))
    assert _turn(world, src, monkeypatch).status == "rate_limited"
    other = dataclasses.replace(src, name="other-slack")
    world.store.states["other-slack"] = world.store.states["eng-slack"] | {
        "detail": json.dumps({"slack_channels": {}})
    }
    result = _turn(world, other, monkeypatch)
    assert result.status == "rate_limited" and world.slack.methods() == ["auth.test"]
    world.advance(31)
    assert _turn(world, other, monkeypatch).status == "ok"
    assert "users.conversations" in world.slack.methods()


@pytest.mark.parametrize(
    ("change", "status", "stopped"),
    [
        ({"private": True}, "channel_private", True),
        ({"external": True}, "channel_external", True),
        ({"archived": True}, "archived", False),
        ({"member": False}, "not_in_channel", False),
    ],
)
def test_each_channel_state_is_recorded(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    status: str,
    stopped: bool,
) -> None:
    src = _added(world)
    world.slack.channel(DESIGN, "design", **change)
    entry = _turn(world, src, monkeypatch).kind_state["slack_channels"][DESIGN]
    assert entry["status"] == status and bool(entry["stopped_at"]) is stopped


def test_a_channel_slack_no_longer_finds_is_confirmed_before_it_is_recorded(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    del world.slack.channels[DESIGN]
    result = _turn(world, src, monkeypatch)
    assert world.slack.methods()[-2:] == ["conversations.info", "conversations.history"]
    floor = slack_domain.read_floor(T0.isoformat(), 30)
    assert world.slack.requests[-1].url.params["oldest"] == slack_domain.ts_of(floor)  # type: ignore[arg-type]
    assert result.kind_state["slack_channels"][DESIGN]["status"] == "channel_not_found"


@pytest.mark.parametrize(
    ("history", "status"),
    [
        (refused("missing_scope", needed="groups:history"), "channel_private"),
        (refused("missing_scope", needed="channels:history"), None),
        (httpx.Response(503), "ok"),
        (httpx.Response(200, json={"ok": True, "messages": []}), "ok"),
    ],
)
def test_a_channel_not_found_then_another_answer_is_settled_or_left(
    world: _World, monkeypatch: pytest.MonkeyPatch, history: httpx.Response, status: str | None
) -> None:
    src = _added(world, links=[LINK, f"https://acme.slack.com/archives/{LEADERSHIP}"])
    world.slack.channels[DESIGN]["is_member"] = False  # off the app's list
    world.slack.queue("conversations.info", refused("channel_not_found"))
    world.slack.queue("conversations.history", history)
    result = _turn(world, src, monkeypatch)
    if status is None:  # a scope the token lacks refuses it
        assert result.status == "credential_invalid"
        return
    assert result.kind_state["slack_channels"][DESIGN]["status"] == status
    assert result.kind_state["slack_channels"][LEADERSHIP]["status"] == "ok"
    if status == "ok":
        assert result.status == "failed"
    else:
        assert result.kind_state["slack_channels"][DESIGN]["stopped_at"]


def test_an_entry_made_for_another_read_from_starts_over_keeping_when_it_stopped(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    stale = {"read_from": "2026-01-01T00:00:00+00:00", "name": "design"}
    stale |= {"status": "channel_private", "stopped_at": "2026-02-01T00:00:00+00:00"}
    world.store.states["eng-slack"]["detail"] = json.dumps({"slack_channels": {DESIGN: stale}})
    entry = _turn(world, src, monkeypatch).kind_state["slack_channels"][DESIGN]
    assert (entry["status"], entry["read_from"], entry["stopped_at"]) == (
        "ok",
        T0.isoformat(),
        stale["stopped_at"],
    )


def test_a_turn_refuses_a_token_of_another_workspace_than_the_stored_documents(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    lost = dataclasses.replace(src, config={})
    world.store.states["eng-slack"]["detail"] = json.dumps({})

    async def _copies(org: str, namespace: str, tag: str) -> list[dict[str, str]]:
        return [{"source_uri": f"slack://T0OTHER99/{DESIGN}/1733234567.000100"}]

    world.store.every_copy = _copies  # type: ignore[attr-defined]
    result = _turn(world, lost, monkeypatch)
    assert result.status == "credential_invalid" and "another workspace" in result.error

    async def _none(org: str, namespace: str, tag: str) -> list[dict[str, str]]:
        return []

    world.store.every_copy = _none  # type: ignore[attr-defined]
    world.store.states["eng-slack"]["detail"] = json.dumps({})
    result = _turn(world, lost, monkeypatch)
    assert result.kind_state["slack_config"] == {"team_id": TEAM, "backfill_days": 0}
