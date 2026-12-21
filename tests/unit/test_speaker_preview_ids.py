"""The ids a person preview answers in clear and nowhere else: each matched chat member id
with its display names and current name, the search forms, the upstream ids the request
may give, and that no stored record of the preview, nor its audit row, holds an id in
clear. CH-free."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.erasure.app import speaker_preview as sp
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.scopes import MAX_IDENTIFIERS
from server.knowledge.app import speaker_documents as docs
from server.knowledge.app.person_directory import MemberNames
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.test_speaker_preview import (
    ORG,
    ORG_ADMIN,
    Doc,
    World,
    _ids,
    _input,
    _preview,
    install_world,
)

CHAT = KnowledgeSource(
    org=ORG,
    namespace="eng",
    name="general",
    kind="slack",
    source_id="11111111-2222-4333-8444-000000000002",
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = install_world(monkeypatch)
    w.sources = docs.SpeakerSources(
        ORG, (CHAT,), {("eng", "general"): "slack"}, frozenset(), served=(CHAT,)
    )
    w.spaces = [docs.SlackSpace("xoxb-1", CHAT, (("eng", "general"),))]
    return w


def _thread(member: str = "U07", label: str = "Ana Ruiz") -> Doc:
    """A chat thread where member `member` speaks under `label`, with no email stored."""
    return Doc(
        ns="eng",
        uri="slack://C1/1",
        title="#general",
        participants=[(label, "", member), ("Ben", "", "U99")],
        turns=[(label, 0, "the export is ready for review"), ("Ben", 1, "thanks")],
        kind="chat",
        sources=("general",),
    )


def _chat_ids(out: Any) -> list[dict[str, Any]]:
    [block] = out.namespaces
    return [
        {k: v for k, v in m.model_dump().items() if k != "id_sha256"}
        for m in block.matched_ids
        if m.kind == "slack"
    ]


async def test_a_member_id_found_by_email_carries_its_labels_and_current_name(
    world: World,
) -> None:
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.directory = {"general": MemberNames(names={"U07": "ana.r"})}
    world.docs = [_thread()]
    out = await _preview(world)
    assert _chat_ids(out) == [
        {
            "kind": "slack",
            "id": "U07",
            "step": "slack_id",
            "display_names": ["Ana Ruiz"],
            "current_name": "ana.r",
            "no_display_name": False,
        }
    ]
    # The shipped resolution line is answered as before.
    [resolved] = out.namespaces[0].resolved
    assert (resolved.email, resolved.member_ids) == ("ana@acme.com", ["U07"])


async def test_a_member_id_stored_beside_the_email_finds_the_threads_that_store_none(
    world: World,
) -> None:
    # S8 reads the map that stores U07 beside the email; the thread stores no email.
    world.stored = [docs.StoredId("eng", "U07", "ana@acme.com")]
    stored_beside = Doc(
        ns="eng",
        uri="slack://C1/0",
        title="#general",
        participants=[("Ana Ruiz", "ana@acme.com", "U07")],
        turns=[("Ana Ruiz", 0, "hello all")],
        kind="chat",
        sources=("general",),
    )
    world.docs = [stored_beside, _thread()]
    out = await _preview(world)
    bases = {d.source_uri: (d.match_basis, d.role) for d in out.namespaces[0].documents}
    assert bases == {"slack://C1/0": ("email", "spoke"), "slack://C1/1": ("slack_id", "spoke")}
    [m] = _chat_ids(out)
    assert (m["id"], m["step"], m["display_names"]) == ("U07", "email", ["Ana Ruiz"])


async def test_a_member_id_with_no_name_anywhere_says_so(world: World) -> None:
    out = await _preview(world, identifiers=_ids(slack_user_ids=["U42"]))
    [m] = _chat_ids(out)
    assert (m["step"], m["display_names"], m["current_name"]) == ("supplied", [], "")
    assert m["no_display_name"] is True
    assert out.search_forms == ["@U42", "<@U42>"]


async def test_every_member_id_the_workspaces_found_is_matched_and_keys_its_threads(
    world: World,
) -> None:
    """Fails when one workspace's lookup hides another's member id for the same email, or a
    member id stored beside the email hides the one the lookup found (an account made
    again): the thread naming the person by the hidden id alone would not be listed, and
    `matched_ids` would disagree with `resolved`."""
    world.slack = docs.SlackResolution(
        {
            "eng": (
                (
                    docs.SlackFound("ana@acme.com", "acme", ("U07",)),
                    docs.SlackFound("ana@acme.com", "acme-eu", ("W09",)),
                ),
                (),
            )
        }
    )
    world.stored = [docs.StoredId("eng", "U01", "ana@acme.com")]
    world.docs = [
        _thread("W09"),
        Doc(
            ns="eng",
            uri="slack://C1/2",
            title="#general",
            participants=[("Ana R.", "", "U07"), ("Ben", "", "U99")],
            turns=[("Ana R.", 0, "shipping today"), ("Ben", 1, "ok")],
            kind="chat",
            sources=("general",),
        ),
    ]
    out = await _preview(world)
    assert [(m["id"], m["step"]) for m in _chat_ids(out)] == [
        ("U01", "email"),
        ("U07", "slack_id"),
        ("W09", "slack_id"),
    ]
    [block] = out.namespaces
    assert sorted(d.source_uri for d in block.documents) == ["slack://C1/1", "slack://C1/2"]
    resolved = {i for r in block.resolved for i in r.member_ids}
    assert resolved <= {m.id for m in block.matched_ids}


def _two_workspaces(world: World) -> None:
    """`eng` reads one workspace (`general`) and `ops` another (`random`)."""
    ops = KnowledgeSource(**{**CHAT.__dict__, "namespace": "ops", "name": "random"})
    world.sources = docs.SpeakerSources(
        ORG,
        (CHAT, ops),
        {("eng", "general"): "slack", ("ops", "random"): "slack"},
        frozenset(),
        served=(CHAT, ops),
    )
    world.spaces = [
        docs.SlackSpace("xoxb-1", CHAT, (("eng", "general"),)),
        docs.SlackSpace("xoxb-2", ops, (("ops", "random"),)),
    ]
    world.discussion, world.admin_of = ["eng", "ops"], {"eng", "ops"}


async def test_every_workspace_is_asked_every_member_id_once_by_the_lookups_deadline(
    world: World,
) -> None:
    """Fails when a workspace is not asked an id every block answers, so a namespace
    would say its chat source has no name for an id it never asked; or when the names pass
    may run past the share of the preview's deadline the lookups take."""
    _two_workspaces(world)
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.stored = [docs.StoredId("ops", "W09", "ana@acme.com")]
    started = time.monotonic()
    await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["eng", "ops"],
        identifiers=_ids(emails=["ana@acme.com"], slack_user_ids=["U42"]),
    )
    ids = ["U07", "U42", "W09"]
    assert sorted(world.names_asked) == [("general", ids), ("random", ids)]
    assert all(by <= started + sp.LOOKUP_S + 1 for by in world.names_by)


async def test_a_workspace_read_only_by_unsearched_namespaces_is_asked_no_names(
    world: World,
) -> None:
    """Fails when the names pass asks a workspace read only by a namespace left unsearched
    (its ids would pass what an erasure request takes): the pass would spend that
    workspace's budget, and an id would carry the name it shows there."""
    _two_workspaces(world)
    world.stored = [
        *(docs.StoredId("eng", f"U{i:03d}", "ana@acme.com") for i in range(MAX_IDENTIFIERS + 1)),
        docs.StoredId("ops", "W09", "ana@acme.com"),
    ]
    world.directory = {
        "general": MemberNames(names={"W09": "Ana in eng"}),
        "random": MemberNames(names={"W09": "Ana Ruiz"}),
    }
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"])
    assert out.unchecked_namespaces == ["eng"]
    assert world.names_asked == [("random", ["W09"])]
    [block] = out.namespaces
    assert [(m.id, m.current_name) for m in block.matched_ids] == [("W09", "Ana Ruiz")]


async def test_a_names_pass_that_failed_reads_as_unknown_only_where_its_sources_are(
    world: World,
) -> None:
    """Fails when one workspace's failed pass leaves a member id nameless in a namespace
    whose own chat source answered: it would show no name, no `no_display_name` and no
    line saying why."""
    _two_workspaces(world)
    world.directory = {"random": MemberNames(readable=False)}
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["eng", "ops"],
        identifiers=_ids(slack_user_ids=["U42"]),
    )
    by_ns = {b.namespace: b for b in out.namespaces}
    assert [m.no_display_name for m in by_ns["eng"].matched_ids] == [True]
    assert [m.no_display_name for m in by_ns["ops"].matched_ids] == [False]
    assert [u.reason for u in by_ns["eng"].unchecked] == []
    assert [(u.reason, u.source_name) for u in by_ns["ops"].unchecked] == [
        ("directory_unreadable", "random")
    ]


async def test_a_names_pass_that_failed_never_reads_as_no_name(world: World) -> None:
    """Fails when a rate-limited or timed-out names pass answers `no_display_name`: the
    tab and the CLI would say the chat source has no name for an id it never answered."""
    world.directory = {"general": MemberNames(readable=False)}
    out = await _preview(world, identifiers=_ids(slack_user_ids=["U42"]))
    [m] = _chat_ids(out)
    assert (m["current_name"], m["no_display_name"]) == ("", False)
    [line] = [u for u in out.namespaces[0].unchecked if u.reason == "directory_unreadable"]
    assert (line.source_name, line.documents) == ("general", None)
    assert "couldn't read the workspace's member names" in line.hint


async def test_a_workspace_that_never_answered_never_reads_as_no_name(world: World) -> None:
    """Fails when a chat source whose token opened no workspace (auth.test failed, its
    budget refused the call, its credential no longer opens) gets no names pass and its
    member ids answer `no_display_name`, as though the source had answered."""
    world.spaces = []
    world.slack = docs.SlackResolution({}, unanswered=(("eng", "general"),))
    world.stored = [docs.StoredId("eng", "U07", "ana@acme.com")]
    out = await _preview(world, identifiers=_ids(emails=["ana@acme.com"], slack_user_ids=["U42"]))
    assert world.names_asked == []
    assert [(m["id"], m["no_display_name"]) for m in _chat_ids(out)] == [
        ("U07", False),
        ("U42", False),
    ]
    [line] = [u for u in out.namespaces[0].unchecked if u.reason == "directory_unreadable"]
    assert (line.source_name, line.documents) == ("general", None)


async def test_the_search_forms_hold_each_form_once_emails_then_ids_then_names(
    world: World,
) -> None:
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.directory = {"general": MemberNames(names={"U07": "Ana Ruiz"})}
    world.docs = [_thread()]
    ids = _ids(
        emails=["ana@acme.com"], speaker_names=["Ana Ruiz"], upstream_ids=["github:octo-ana"]
    )
    out = await _preview(world, identifiers=ids)
    assert out.search_forms == [
        "ana@acme.com",
        "octo-ana",
        "@octo-ana",
        "@Ana Ruiz",
        "@U07",
        "<@U07>",
        "Ana Ruiz",
    ]


async def test_no_stored_record_nor_the_audit_row_holds_an_id_in_clear(world: World) -> None:
    world.slack = docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", ("U07",)),), ())}
    )
    world.docs = [_thread()]
    request = _input(identifiers=_ids(emails=["ana@acme.com"], upstream_ids=["github:octo-ana"]))
    out = await sp.speaker_preview(request, caller=None)
    assert {m.id for b in out.namespaces for m in b.matched_ids} == {"U07"}
    stored = json.dumps(sorted(world.record.items()))
    subject = sp.preview_audit_subject(request, out.model_dump())
    for value in (stored, json.dumps(subject)):
        assert "U07" not in value and "octo-ana" not in value
    assert subject["identifiers"]["upstream_ids"] == 1
    assert person_hash(ORG, "uid", "github:octo-ana") in subject["person_sha256"]


@pytest.mark.parametrize(
    ("value", "text"),
    [
        ("tracker:7", "KIND one of github"),
        ("slack:U07", "give a chat member id as slack_user_ids"),
        ("github:", "KIND:ID"),
        ("octo", "KIND:ID"),
    ],
)
def test_an_upstream_id_of_no_searched_kind_is_refused_naming_the_kinds(
    value: str, text: str
) -> None:
    with pytest.raises(PydanticValidationError, match=text):
        _input(identifiers=_ids(upstream_ids=[value]))


def test_an_upstream_id_alone_names_the_person_and_twenty_is_the_most() -> None:
    assert _input(identifiers=_ids(upstream_ids=["github:octo"])).identifiers.upstream_ids
    with pytest.raises(PydanticValidationError, match="at most 20 items"):
        _input(identifiers=_ids(upstream_ids=[f"github:u{i}" for i in range(21)]))


async def test_a_namespace_whose_stored_ids_were_not_read_in_full_is_left_unsearched(
    world: World,
) -> None:
    world.discussion, world.admin_of = ["eng", "ops"], {"eng", "ops"}
    world.stored_cut = {"ops"}
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"])
    assert [b.namespace for b in out.namespaces] == ["eng"]
    assert (out.unchecked_namespaces, out.truncated) == (["ops"], True)
