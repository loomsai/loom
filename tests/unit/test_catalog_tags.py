"""The tags a card owner's copies carry (`server.knowledge.domain.card_tags`): what a
source's card, its facets and its repository give each copy, the path facets of a
repository document, what a rewrite takes off and keeps, when a copy is written again and
what a write stamps; and how a write and the leg read an owner's card
(`server.knowledge.app.catalog_tags`)."""

from __future__ import annotations

import asyncio
import dataclasses
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any

import pytest

from server.knowledge.app import catalog_tags as ct
from server.knowledge.domain import card_tags, kinds
from server.knowledge.domain.catalog_card import TAG_VALUE_MAX, item_key_of
from server.knowledge.domain.source_fields import CATALOG_TAGS_KEY
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    REPO_DOCUMENTS_ACTOR,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
    turn_lease_name,
)
from server.knowledge.store import catalog as catalog_store
from server.settings import settings

ORG, NS = "acme", "support"
THREAD = "slack://T0123ABCD/C1/1700000000.000100"
DAY = "slack://T0123ABCD/C1/day/2026-01-05"
FILE = "https://docs.example.com/document/d/doc1/edit"


def _source(**over: Any) -> KnowledgeSource:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "name": "team-chat",
        "kind": "slack",
        "source_id": "s_1",
    }
    return KnowledgeSource(**(fields | over))


SLACK = card_tags.Wanted(
    admin=("team:support",),
    item_tags={"channel:C1": ("topic:oncall",)},
    channel_names={"C1": "On Call"},
    prefixes=("channel:", "created:", "author:"),
)


class _Cards(dict[tuple[str, str, str, str], dict[str, Any]]):
    """The card rows `read_card_tags` answers, by (org, namespace, card key, source id),
    and the keys each read asked for."""

    reads: list[list[tuple[str, str, str, str]]]


@pytest.fixture
def cards(monkeypatch: pytest.MonkeyPatch) -> _Cards:
    rows = _Cards()
    rows.reads = []

    async def read_card_tags(keys: Any) -> dict[Any, Any]:
        rows.reads.append(list(keys))
        return {k: rows[k] for k in keys if k in rows}

    monkeypatch.setattr(catalog_store, "read_card_tags", read_card_tags)
    return rows


def _card(tags: list[str], items: dict[str, list[str]] | None = None, version: int = 3) -> Any:
    return {"tags": tags, "item_tags": items or {}, "version": version}


# ---- the item key and the facets


@pytest.mark.parametrize(
    ("uri", "key"),
    [
        (THREAD, "channel:C1"),
        (DAY, "channel:C1"),
        (THREAD + "#s_1", "channel:C1"),  # a copy's mirrored form
        ("slack://T0123ABCD", ""),  # no channel named
        ("slack://T0123ABCD//1700000000.000100", ""),
        (FILE, ""),
    ],
)
def test_a_chat_address_names_its_channel_and_any_other_none(uri: str, key: str) -> None:
    assert item_key_of(uri) == key


def test_a_facet_value_is_lower_case_with_no_space_or_comma_and_bounded() -> None:
    assert card_tags.facet_value("On Call, EU") == "oncalleu"
    assert len(card_tags.facet_value("x" * 300)) == TAG_VALUE_MAX


@pytest.mark.parametrize(
    ("path", "segments", "facets"),
    [
        ("docs/Guides/setup/intro.md", 1, ["path:guides"]),
        ("docs/Guides/setup/intro.md", 2, ["path:guides", "path:setup"]),
        ("docs/Guides/setup/intro.md", 5, ["path:guides", "path:setup"]),  # two there are
        ("docs/Guides/setup/intro.md", 0, []),
        ("docs/intro.md", 2, []),  # no directory under the root
        ("other/Guides/intro.md", 2, []),  # not under the root
        ("docs/Run Books, EU/a/intro.md", 1, ["path:runbookseu"]),
        ("docs/a/a/intro.md", 2, ["path:a"]),  # distinct
    ],
)
def test_path_facets_name_the_first_directories_under_the_root(
    path: str, segments: int, facets: list[str]
) -> None:
    assert card_tags.path_facets(path, "docs", segments) == facets


def test_a_path_facet_is_cut_to_the_tag_value_bound_and_any_root_spelling_reads_alike() -> None:
    [facet] = card_tags.path_facets(f"/docs/{'d' * 300}/f.md", "docs/", 1)
    assert facet == "path:" + "d" * TAG_VALUE_MAX
    assert card_tags.path_facets("a/b/f.md", "", 1) == ["path:a"]


def test_a_chat_copy_carries_the_card_its_item_and_its_facets() -> None:
    meta = {
        "source_created_at": "2026-01-05T09:00:00+00:00",
        "source_author": "Ann",
        "source_item_type": "slack_thread",
    }
    w = dataclasses.replace(SLACK, author_types=frozenset({"slack_thread"}))
    assert card_tags.managed(w, uri=THREAD, metadata=meta) == (
        "author:Ann",
        "channel:oncall",
        "created:2026-01",
        "team:support",
        "topic:oncall",
    )
    # The writer's name for the channel wins over the state's.
    assert "channel:incidents" in card_tags.managed(
        w, uri=THREAD, metadata=meta, channel_name="Incidents"
    )


def test_a_channel_with_no_known_name_is_tagged_by_its_id() -> None:
    w = dataclasses.replace(SLACK, channel_names={})
    assert "channel:c1" in card_tags.managed(w, uri=DAY, metadata={})


def test_the_author_tag_goes_only_on_an_item_type_the_source_tags() -> None:
    meta = {"source_author": "Ann", "source_item_type": "slack_channel_day"}
    w = dataclasses.replace(SLACK, author_types=frozenset({"slack_thread"}))
    assert not [t for t in card_tags.managed(w, uri=DAY, metadata=meta) if t.startswith("author:")]


def test_a_facet_outside_the_prefixes_is_not_computed() -> None:
    meta = {"source_created_at": "2026-01-05T09:00:00+00:00"}
    w = card_tags.Wanted(admin=("team:a",))  # a repository set's or a worker source's
    assert card_tags.managed(w, uri=THREAD, metadata=meta) == ("team:a",)


def test_a_github_shaped_kind_tags_its_issue_threads_with_their_author(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kind a later build adds: its own tags (`label:`, `state:`, `repository:`) are its
    turn's, and only its facet prefixes are the rewrite's."""
    spec = dataclasses.replace(
        kinds.spec("linear"),
        document_item_types=frozenset({"issue_thread"}),
        author_tags_default=frozenset({"issue_thread"}),
        kind_tag_prefixes=("repository:", "state:", "label:"),
    )
    monkeypatch.setattr(kinds, "SPECS", MappingProxyType({**kinds.SPECS, "linear": spec}))
    src = _source(kind="linear", credential_mode="shared")
    assert kinds.author_types(src) == frozenset({"issue_thread"})
    w = card_tags.Wanted(
        author_types=kinds.author_types(src), prefixes=card_tags.managed_prefixes(src)
    )
    meta = {"source_author": "octo", "source_item_type": "issue_thread"}
    want = card_tags.managed(w, uri="https://tracker.example.com/i/1", metadata=meta)
    assert "author:octo" in want
    tags = ["label:bug", "state:open", "repository:o/r", "author:former", "source:x"]
    assert card_tags.rewritten(tags, (), want, w.prefixes) == [
        "label:bug",
        "state:open",
        "repository:o/r",
        "source:x",
        "author:octo",
    ]


# ---- rewrites


def test_a_rewrite_takes_off_the_stamped_tags_and_the_managed_prefixes_and_keeps_the_rest() -> None:
    tags = ["source-kind:design_doc", "source:chat", "team:old", "channel:old", "mine:keep"]
    want = ("channel:new", "team:new")
    out = card_tags.rewritten(tags, ["team:old"], want, ("channel:",))
    assert out == ["source-kind:design_doc", "source:chat", "mine:keep", "channel:new", "team:new"]


def test_an_order_alone_is_no_rewrite() -> None:
    tags = ["source:chat", "team:b", "team:a"]
    assert not card_tags.needs_rewrite(tags, ["team:a", "team:b"], ("team:a", "team:b"), ())


def test_a_missing_or_stale_tag_is_a_rewrite() -> None:
    assert card_tags.needs_rewrite(["source:chat"], [], ("team:a",), ())
    assert card_tags.needs_rewrite(["source:chat", "team:a"], ["team:a"], (), ())
    assert card_tags.needs_rewrite(
        ["source:chat", "channel:old"], [], ("channel:new",), ("channel:",)
    )


def test_a_stamp_alone_is_no_rewrite() -> None:
    """A copy whose tags are right is not written for its stamp: a facet the stamp does
    not list is found by its prefix, and a listed tag the copy no longer carries takes
    nothing off."""
    facets = ("channel:", "created:")
    tags = ["source:chat", "channel:x", "created:2026-01"]
    assert not card_tags.needs_rewrite(tags, [], ("channel:x", "created:2026-01"), facets)
    assert not card_tags.needs_rewrite(
        ["source:chat", "team:a"], ["team:a", "team:old"], ("team:a",), ()
    )


def test_a_tag_the_writer_gave_itself_is_its_own_whatever_the_card_holds() -> None:
    """A tag no stamp lists and no managed prefix covers is the writer's: the stamp does
    not list it, a card that drops it leaves it, and a rewrite's result is stable."""
    tags = ["source:wiki", "team:a"]
    assert card_tags.listed(tags, [], ("team:a", "topic:x"), ()) == ["topic:x"]
    assert not card_tags.needs_rewrite(tags, [], ("team:a",), ())
    assert card_tags.rewritten(tags, [], (), ()) == tags  # the card dropped it: it stays
    stamped = ["topic:x"]
    out = card_tags.rewritten(tags, stamped, ("team:a", "topic:y"), ())
    assert out == ["source:wiki", "team:a", "topic:y"]
    again = card_tags.listed(tags, stamped, ("team:a", "topic:y"), ())
    assert again == ["topic:y"] and not card_tags.needs_rewrite(
        out, again, ("team:a", "topic:y"), ()
    )


def test_a_worker_sources_own_tags_stay_and_a_card_tag_that_left_goes() -> None:
    src = _source(kind="pages", credential_mode="worker")
    assert card_tags.managed_prefixes(src) == ()  # its put tags are the worker's own
    tags = ["source:notes", "created:2026-01", "label:mine", "team:a"]
    assert card_tags.rewritten(tags, ["team:a"], (), card_tags.managed_prefixes(src)) == tags[:3]


def test_the_stamp_lists_the_managed_tags_the_writer_did_not_give_or_nothing() -> None:
    w = card_tags.Wanted(admin=("team:b", "team:a"))
    tags, meta = card_tags.stamp(w, ["source:x"], uri=FILE, metadata={"k": 1})
    assert tags == ["source:x", "team:a", "team:b"]
    assert meta == {"k": 1, CATALOG_TAGS_KEY: ["team:a", "team:b"]}  # sorted
    tags, meta = card_tags.stamp(w, ["source:x", "team:b"], uri=FILE, metadata={})
    assert tags == ["source:x", "team:b", "team:a"] and meta == {CATALOG_TAGS_KEY: ["team:a"]}
    tags, meta = card_tags.stamp(
        card_tags.Wanted(), ["source:x"], uri=FILE, metadata={CATALOG_TAGS_KEY: ["z"]}
    )
    assert tags == ["source:x"] and meta == {}


def test_the_stamp_lists_no_facet_tag_so_no_erasure_leaves_a_name_in_it() -> None:
    """A facet tag is found by its prefix, never by the stamp: an erasure that takes the
    author and their tag off a copy, as every build does without reading the stamp,
    leaves their name in no metadata value, and the leg finds the copy current."""
    w = dataclasses.replace(SLACK, author_types=frozenset({"slack_thread"}))
    meta = {"source_author": "Ann Lee", "source_item_type": "slack_thread"}
    tags, stamped = card_tags.stamp(w, ["source:team-chat"], uri=THREAD, metadata=meta)
    assert "author:Ann Lee" in tags and "channel:oncall" in tags
    assert stamped[CATALOG_TAGS_KEY] == ["team:support", "topic:oncall"]
    erased = {k: v for k, v in stamped.items() if k != "source_author"}
    left = [t for t in tags if t != "author:Ann Lee"]
    assert "Ann Lee" not in repr(erased)
    want = card_tags.managed(w, uri=THREAD, metadata=erased)
    assert not card_tags.needs_rewrite(left, card_tags.stamped_of(erased), want, w.prefixes)


# ---- what an owner wants


def test_a_served_source_carries_its_repository_and_a_mirrored_one_none(
    cards: _Cards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ct, "trunk_repo_tag", lambda src: "")
    served = _source(kind="gdrive", credential_mode="shared", repo="0123456789")
    w = _run(ct.wanted_for(served))
    assert w.repo_tag == "repo:0123456789" and "repo:" in w.prefixes
    assert "repo:0123456789" in card_tags.managed(w, uri=FILE, metadata={})
    mirrored = dataclasses.replace(served, access=MIRRORED_ACCESS, mirror="acl-" + "a" * 24)
    w = _run(ct.wanted_for(mirrored))
    assert w.repo_tag == "" and "repo:" not in w.prefixes


def test_a_repository_change_changes_the_digest_and_a_card_version_alone_does_not(
    cards: _Cards, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ct, "trunk_repo_tag", lambda src: "")
    src = _source(kind="gdrive", credential_mode="shared", repo="0123456789")
    first = _run(ct.wanted_for(src))
    moved = _run(ct.wanted_for(dataclasses.replace(src, repo="abcdef0123")))
    assert first.digest != moved.digest
    assert dataclasses.replace(first, card_version=9).digest == first.digest
    assert dataclasses.replace(first, admin=("team:a",)).digest != first.digest


@pytest.mark.parametrize(
    "change",
    [
        {"admin": ("team:b",)},
        {"item_tags": {"channel:C1": ("topic:other",)}},
        {"channel_names": {"C1": "Incidents"}},
        {"repo_tag": "repo:0123456789"},
        {"author_types": frozenset({"slack_thread"})},
        {"prefixes": ("channel:", "created:")},
    ],
    ids=lambda change: next(iter(change)),
)
def test_every_input_of_managed_changes_the_digest(change: dict[str, Any]) -> None:
    assert dataclasses.replace(SLACK, **change).digest != SLACK.digest


def test_the_digest_is_stable_and_changes_with_the_managed_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pinned = "8eb151839c0c72e536745e522a1da9e69883cd26d6fe248edb6784a711b7f4fa"
    assert card_tags.Wanted().digest == pinned  # the same in every process and run
    monkeypatch.setattr(card_tags, "MANAGED_VERSION", card_tags.MANAGED_VERSION + 1)
    assert card_tags.Wanted().digest != pinned


def test_a_channel_rename_changes_the_digest_and_the_channel_tag() -> None:
    renamed = dataclasses.replace(SLACK, channel_names={"C1": "Incidents"})
    assert renamed.digest != SLACK.digest
    assert dataclasses.replace(SLACK, channel_names={"C1": "On Call"}).digest == SLACK.digest
    want = card_tags.managed(renamed, uri=THREAD, metadata={})
    assert "channel:incidents" in want and "channel:oncall" not in want
    tags = ["source:team-chat", *card_tags.managed(SLACK, uri=THREAD, metadata={})]
    assert card_tags.needs_rewrite(tags, [], want, renamed.prefixes)
    assert "channel:oncall" not in card_tags.rewritten(tags, [], want, renamed.prefixes)


def _slack_states(monkeypatch: pytest.MonkeyPatch, reads: list[Any]) -> None:
    async def read_states_of(org: str, keys: Any, **_: Any) -> dict[Any, Any]:
        reads.append((org, dict(keys)))
        detail = '{"slack_channels": {"C1": {"name": "ops"}, "C2": {}}}'
        return {key: {"detail": detail} for key in keys}

    monkeypatch.setattr(ct.source_store, "read_states_of", read_states_of)


def test_a_write_reads_the_card_through_the_cache_and_names_its_channel_itself(
    cards: _Cards, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _source()
    cards[(ORG, NS, "team-chat", "s_1")] = _card(["team:a"], {"channel:C1": ["topic:x"]})
    states: list[Any] = []
    _slack_states(monkeypatch, states)
    w = _run(ct.wanted_for(src))
    assert (w.admin, w.item_tags, w.card_version) == (("team:a",), {"channel:C1": ("topic:x",)}, 3)
    assert w.channel_names == {} and states == []
    cards[(ORG, NS, "team-chat", "s_1")] = _card(["team:b"], version=4)
    assert _run(ct.wanted_for(src)).admin == ("team:a",)  # cached
    assert len(cards.reads) == 1


def test_the_leg_reads_every_card_at_once_and_each_orgs_channels(
    cards: _Cards, monkeypatch: pytest.MonkeyPatch
) -> None:
    chat = _source()
    chat_b = _source(name="ops-chat", source_id="s_2")
    files = _source(name="decks", kind="gdrive", source_id="s_3")
    elsewhere = _source(namespace="sales", source_id="s_4")
    other_org = _source(org="globex", source_id="s_5")
    mirror = "acl-" + "d" * 24
    held = _source(name="dm", source_id="s_6", access=MIRRORED_ACCESS, mirror=mirror)
    cards[(ORG, NS, "team-chat", "s_1")] = _card(["team:a"], version=4)
    states: list[Any] = []
    _slack_states(monkeypatch, states)
    found = [ct.source_owner(s) for s in (chat, chat_b, files, elsewhere, other_org, held)]
    owners = [o for o in found if o is not None]
    owners.append(ct.repository_owner(ORG, NS, "r1"))
    wanted = _run(ct.wanted_of(owners))
    [read] = cards.reads  # one read across orgs
    assert read == [(o.org, *o.card) for o in owners]
    # The chat sources' states, one read per org, a mirrored one's in its mirror by its
    # id; none for a file store.
    assert sorted(states, key=lambda r: r[0]) == [
        (
            ORG,
            {
                (NS, "team-chat"): "s_1",
                (NS, "ops-chat"): "s_2",
                ("sales", "team-chat"): "s_4",
                (mirror, "s_6"): "s_6",
            },
        ),
        ("globex", {(NS, "team-chat"): "s_5"}),
    ]
    first, second, decks = wanted[:3]
    assert first.admin == ("team:a",) and first.card_version == 4
    assert first.channel_names == second.channel_names == {"C1": "ops"}
    assert decks.channel_names == {} and decks.admin == ()
    assert wanted[-1] == card_tags.Wanted()  # a repository set with no card
    # The fresh read leaves the card in the cache for this process's writes.
    cards[(ORG, NS, "team-chat", "s_1")] = _card(["team:b"], version=5)
    assert _run(ct.wanted_for(chat)).admin == ("team:a",)


def test_a_card_written_for_another_source_id_gives_nothing(cards: _Cards) -> None:
    cards[(ORG, NS, "team-chat", "s_old")] = _card(["team:a"])
    assert _run(ct.wanted_for(_source(kind="gdrive"))).admin == ()


def test_a_repository_sets_wanted_tags_are_its_cards_alone(cards: _Cards) -> None:
    cards[(ORG, NS, "repo:r1", "")] = _card(["team:docs"], version=2)
    w = _run(ct.wanted_for_repository(ORG, NS, "r1"))
    assert (w.admin, w.prefixes, w.card_version) == (("team:docs",), (), 2)
    [fresh] = _run(ct.wanted_of([ct.repository_owner(ORG, NS, "r1")]))
    assert fresh == w


def test_cached_cards_are_settled_a_refresh_after_the_edit() -> None:
    edited = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
    w = card_tags.Wanted(card_version=int(edited.timestamp()) * 10**9)
    ttl = timedelta(seconds=settings.runtime_overrides_refresh_seconds)
    assert not ct.cards_settled(w, edited + ttl - timedelta(milliseconds=1))
    assert ct.cards_settled(w, edited + ttl)
    assert ct.cards_settled(card_tags.Wanted(), edited)  # no card


def test_the_owners_hold_their_copies_their_state_and_their_lease() -> None:
    owner = ct.source_owner(_source())
    assert owner is not None
    assert owner.copies == (NS, "source:team-chat")
    assert owner.card == (NS, "team-chat", "s_1")
    assert owner.state_at == (NS, "catalog_tags:s_1")
    assert (owner.actor, owner.lease) == (
        SYNC_WORKER_ACTOR,
        turn_lease_name(ORG, NS, "team-chat"),
    )
    mirror = "acl-" + "b" * 24
    held = ct.source_owner(_source(access=MIRRORED_ACCESS, mirror=mirror))
    assert held is not None and held.copies == (mirror, "source-id:s_1")
    assert held.state_at == (mirror, "catalog_tags:s_1")  # its cursor names mirror addresses
    assert ct.source_owner(_source(access=MIRRORED_ACCESS)) is None  # no mirror known
    repo = ct.repository_owner(ORG, NS, "r1")
    assert repo.copies == (NS, "repo:r1") and repo.actor == REPO_DOCUMENTS_ACTOR
    assert repo.card == (NS, "repo:r1", "") and repo.state_at == (NS, "catalog_tags:repo:r1")


def _run(aw: Any) -> Any:
    return asyncio.run(aw)
