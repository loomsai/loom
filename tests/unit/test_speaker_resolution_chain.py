"""How a person preview resolves the person's upstream ids, each with the step that found
it: a member id stored beside one of the person's emails keeps `email` and a workspace's
lookup adds its others, a lookup miss falls to the ids given, an id given keeps `supplied`
where an email also resolved it, a chat member id keys every block as the erasure built
from the answer keys every namespace, one the request leaves out keys none, the ids stay
within what an erasure request takes, and `resolved` lists every one for a builder that
reads only it. CH-free."""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest
from loom.erasure import speaker_request_from_preview
from pydantic import ValidationError as PydanticValidationError

from server.erasure.api.models_speaker import ErasureSpeakerPreviewInput
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.erasure.domain.scopes import MAX_IDENTIFIERS, parse_speaker_scope
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.sources import KnowledgeSource
from tests.unit.test_speaker_preview import (
    ORG,
    ORG_ADMIN,
    Doc,
    World,
    _ids,
    _preview,
    install_world,
)

CHAT = sm.CHAT_KIND
GENERAL = KnowledgeSource(
    org=ORG,
    namespace="eng",
    name="general",
    kind=CHAT,
    source_id="11111111-2222-4333-8444-000000000001",
)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = install_world(monkeypatch)
    w.sources = docs.SpeakerSources(
        ORG, (GENERAL,), {("eng", "general"): CHAT}, frozenset(), served=(GENERAL,)
    )
    return w


def _stored(ident: str, email: str = "ana@acme.com", ns: str = "eng") -> docs.StoredId:
    return docs.StoredId(ns, ident, email)


def _found(*member_ids: str) -> docs.SlackResolution:
    return docs.SlackResolution(
        {"eng": ((docs.SlackFound("ana@acme.com", "acme", member_ids),), ())}
    )


def _matched(out: object) -> list[tuple[str, str, str]]:
    [block] = out.namespaces  # type: ignore[attr-defined]
    return [(m.kind, m.id, m.step) for m in block.matched_ids]


def test_an_id_stored_beside_the_email_keeps_email_and_the_lookups_others_match_too() -> None:
    """Fails when an id the lookup found is dropped because another is stored beside the
    same email (an account made again), or when an id found both ways loses `email`."""
    found = sm.resolve(
        ["Ana@Acme.com"],
        {"ana@acme.com": ["U01", "U07"]},
        [],
        {"ana@acme.com": ["U07"]},
    )
    assert found == {
        "U07": sm.MatchedId(CHAT, "U07", "email"),
        "U01": sm.MatchedId(CHAT, "U01", "slack_id"),
    }


def test_an_id_stored_beside_one_email_keeps_email_where_the_lookup_found_it_for_another() -> None:
    found = sm.resolve(
        ["a@acme.com", "b@acme.com"],
        {"a@acme.com": ["U07"]},
        [],
        {"b@acme.com": ["U07"]},
    )
    assert found == {"U07": sm.MatchedId(CHAT, "U07", "email")}


def test_a_lookup_miss_falls_to_the_ids_given() -> None:
    assert sm.resolve(["ana@acme.com"], {}, ["U09"], {}) == {
        "U09": sm.MatchedId(CHAT, "U09", "supplied")
    }


def test_an_id_given_that_an_email_also_resolved_keeps_supplied() -> None:
    found = sm.resolve(["ana@acme.com"], {"ana@acme.com": ["U07"]}, ["U07"], {})
    assert found == {"U07": sm.MatchedId(CHAT, "U07", "supplied")}


async def test_the_preview_answers_each_matched_id_with_its_step(world: World) -> None:
    world.stored = [_stored("U01")]
    world.slack = _found("U07")
    out = await _preview(world, identifiers=_ids(emails=["ana@acme.com"], slack_user_ids=["U42"]))
    assert _matched(out) == [
        (CHAT, "U01", "email"),
        (CHAT, "U07", "slack_id"),
        (CHAT, "U42", "supplied"),
    ]
    [block] = out.namespaces
    assert block.matched_ids[0].id_sha256 == person_hash(ORG, "uid", f"{CHAT}:U01")


async def test_a_login_given_is_matched_as_given_in_its_repository(world: World) -> None:
    """A login the change history holds no row of is answered as given."""
    world.discussion, world.admin_of = ["code-app"], {"code-app"}
    world.repositories = {"code-app": "acme/app"}
    out = await _preview(
        world, namespaces=["code-app"], identifiers=_ids(upstream_ids=["github:Octo-Ana"])
    )
    assert _matched(out) == [(sm.CODE_HOST_KIND, "Octo-Ana", "supplied")]


def _row(login: str) -> tuple[str, dict[str, object]]:
    return (login, {"number": 7, "row_kind": "change", "time": datetime(2026, 11, 3, tzinfo=UTC)})


async def test_a_login_given_in_another_case_is_answered_as_the_history_writes_it(
    world: World,
) -> None:
    """Fails when a login is answered as typed where the change history writes it in
    another case: `id`, `id_sha256` and the search forms would not be the
    `uid:github:<login>` a keep-out entry and a text hold. A spelling only a namespace
    outside the requester's view holds is not answered."""
    world.discussion, world.admin_of = ["code-app"], {"code-app"}
    world.repositories = {"code-app": "acme/app", "code-closed": "acme/closed"}
    world.code_rows = {"code-app": [_row("Octo-Ana")], "code-closed": [_row("OCTO-ANA")]}
    out = await _preview(
        world, namespaces=["code-app"], identifiers=_ids(upstream_ids=["github:octo-ana"])
    )
    [m] = out.namespaces[0].matched_ids
    assert (m.id, m.step) == ("Octo-Ana", "supplied")
    assert m.id_sha256 == person_hash(ORG, "uid", "github:Octo-Ana")
    assert out.search_forms == ["Octo-Ana", "@Octo-Ana"]
    assert [r.number for r in out.namespaces[0].code_rows] == [7]
    # Under ["*"] the hidden repository's spelling is not answered either.
    world.discussion, world.hidden = [], ["code-closed"]
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        identifiers=_ids(upstream_ids=["github:octo-ana"]),
    )
    assert [b.namespace for b in out.namespaces] == ["code-app"]
    assert _matched(out) == [(sm.CODE_HOST_KIND, "Octo-Ana", "supplied")]


async def test_the_matched_ids_find_the_documents_their_maps_key(world: World) -> None:
    """Fails when a member id the lookup found is not a key of the namespace's block: the
    thread whose participant carries it, and no email, would not be listed."""
    world.slack = _found("U07")
    world.docs = [
        Doc(
            ns="eng",
            uri="slack://C1/1",
            title="#general",
            participants=[("Ana", "", "U07"), ("Ben", "", "U99")],
            turns=[("Ana", 0, "the export drops the last row of every page"), ("Ben", 1, "ok")],
            kind="chat",
            sources=("general",),
        )
    ]
    out = await _preview(world)
    [doc] = out.namespaces[0].documents
    assert (doc.source_uri, doc.match_basis, doc.role) == ("slack://C1/1", "slack_id", "spoke")


def _two_namespaces(world: World) -> None:
    """`eng` and `ops`, each with a chat source and a thread naming the person by U07
    alone; `wiki` with no chat source or document."""
    ops = KnowledgeSource(**{**GENERAL.__dict__, "namespace": "ops"})
    world.sources = docs.SpeakerSources(
        ORG,
        (GENERAL, ops),
        {("eng", "general"): CHAT, ("ops", "general"): CHAT},
        frozenset(),
        served=(GENERAL, ops),
    )
    world.discussion, world.admin_of = ["eng", "ops", "wiki"], {"eng", "ops", "wiki"}
    world.counts = {ns: {"source:general": {"chat": 1}} for ns in ("eng", "ops")}
    world.docs = [
        Doc(
            ns=ns,
            uri="slack://C1/1",
            title="#general",
            participants=[("Ana", "", "U07"), ("Ben", "", "U99")],
            turns=[("Ana", 0, "the export drops the last row"), ("Ben", 1, "ok")],
            kind="chat",
            sources=("general",),
        )
        for ns in ("eng", "ops")
    ]


async def test_an_id_stored_in_one_namespace_keys_every_block_the_request_reaches(
    world: World,
) -> None:
    """Fails when a member id stored beside the email in one namespace keys only that one:
    the erasure built from the answer keys every namespace by it, so it would erase, in
    another, a thread naming the person by that id alone that the preview never listed."""
    _two_namespaces(world)
    world.stored = [_stored("U07", ns="ops")]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops", "wiki"])
    by_ns = {b.namespace: b for b in out.namespaces}
    assert {ns: [(m.id, m.step) for m in b.matched_ids] for ns, b in by_ns.items()} == {
        "eng": [("U07", "email")],
        "ops": [("U07", "email")],
        "wiki": [],
    }
    assert {ns: [d.source_uri for d in b.documents] for ns, b in by_ns.items()} == {
        "eng": ["slack://C1/1"],
        "ops": ["slack://C1/1"],
        "wiki": [],
    }
    # The request built from the answer reaches what the preview listed, no more: the ids
    # it keys every namespace by are the ones the blocks were keyed by.
    request = speaker_request_from_preview(
        {"request": {"identifiers": _ids(emails=["ana@acme.com"])}, "answer": out.model_dump()},
        requester="dana@acme.com",
    )
    scope = json.loads(request["scope_value"])
    assert scope["identifiers"]["slack_user_ids"] == ["U07"]
    assert scope["namespaces"] == ["eng", "ops", "wiki"]


async def test_an_id_left_out_keys_no_block_and_no_request(world: World) -> None:
    """Fails when an id the admin left out (another member's account under a reused
    email) still keys a block, is answered, or reaches the request built from the answer:
    the erasure would remove that member's turns."""
    _two_namespaces(world)
    world.stored = [_stored("U07", ns="ops"), _stored("U01", ns="eng")]
    world.slack = _found("U07")
    world.spaces = [docs.SlackSpace("xoxb-1", GENERAL, (("eng", "general"), ("ops", "general")))]
    ids = _ids(emails=["ana@acme.com"], left_out_slack_user_ids=["U07"])
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"], identifiers=ids)
    by_ns = {b.namespace: b for b in out.namespaces}
    assert {ns: [m.id for m in b.matched_ids] for ns, b in by_ns.items()} == {
        "eng": ["U01"],
        "ops": ["U01"],
    }
    assert [d for b in out.namespaces for d in b.documents] == []
    # The lookup found only U07: its line is gone, and U01, stored beside the email, is
    # listed with no workspace.
    assert [(r.workspace, r.member_ids) for r in by_ns["eng"].resolved] == [("", ["U01"])]
    assert world.names_asked == [("general", ["U01"])]
    request = speaker_request_from_preview(
        {"request": {"identifiers": ids}, "answer": out.model_dump()}, requester="dana@acme.com"
    )
    assert json.loads(request["scope_value"])["identifiers"]["slack_user_ids"] == ["U01"]


def test_an_id_both_given_and_left_out_is_refused() -> None:
    with pytest.raises(PydanticValidationError, match="not both"):
        ErasureSpeakerPreviewInput(
            org=ORG,
            namespaces=["eng"],
            identifiers=_ids(slack_user_ids=["U07"], left_out_slack_user_ids=["U07"]),
        )


def _member_ids(n: int, ns: str, start: int = 0) -> list[docs.StoredId]:
    return [_stored(f"U{i:03d}", ns=ns) for i in range(start, start + n)]


async def test_a_namespace_whose_ids_pass_what_an_erasure_takes_is_left_unsearched(
    world: World,
) -> None:
    """Fails when a namespace whose maps store more member ids beside the email than an
    erasure request takes (an address several members share) is searched: every id would
    key the request built from the answer, which the server refuses past 20."""
    _two_namespaces(world)
    world.stored = [*_member_ids(MAX_IDENTIFIERS + 1, "eng"), _stored("U900", ns="ops")]
    ids = _ids(emails=["ana@acme.com"])
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"], identifiers=ids)
    assert out.unchecked_namespaces == ["eng"]
    [block] = out.namespaces
    assert [m.id for m in block.matched_ids] == ["U900"]
    request = speaker_request_from_preview(
        {"request": {"identifiers": ids}, "answer": out.model_dump()}, requester="dana@acme.com"
    )
    scope = parse_speaker_scope(request["scope_value"])
    assert (scope.namespaces, scope.slack_user_ids) == (("ops",), ("U900",))


async def test_namespaces_are_searched_while_their_ids_fit_the_request(world: World) -> None:
    """Fails when the ids of several namespaces, each within the bound, add up past what an
    erasure request takes, or when an id left out still counts against it."""
    _two_namespaces(world)
    world.stored = [*_member_ids(11, "eng"), *_member_ids(10, "ops", start=100)]
    ids = _ids(emails=["ana@acme.com"])
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"], identifiers=ids)
    assert ([b.namespace for b in out.namespaces], out.unchecked_namespaces) == (["eng"], ["ops"])
    assert len(out.namespaces[0].matched_ids) == 11
    # One of eng's ids left out: the two namespaces hold 20, what a request takes.
    ids = _ids(emails=["ana@acme.com"], left_out_slack_user_ids=["U000"])
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops"], identifiers=ids)
    assert ([b.namespace for b in out.namespaces], out.unchecked_namespaces) == (
        ["eng", "ops"],
        [],
    )
    request = speaker_request_from_preview(
        {"request": {"identifiers": ids}, "answer": out.model_dump()}, requester="dana@acme.com"
    )
    assert len(parse_speaker_scope(request["scope_value"]).slack_user_ids) == MAX_IDENTIFIERS


async def test_an_earlier_builder_reading_only_resolved_keys_its_request_by_every_id(
    world: World,
) -> None:
    """Fails when a member id only stored beside the email (no workspace's lookup found it)
    is answered in `matched_ids` alone: a request builder of an earlier release reads only
    `resolved`, so its request would miss the id a listed thread was matched by, and every
    confirmation would be refused as stale."""
    _two_namespaces(world)
    world.stored = [_stored("U07", ns="ops")]
    world.slack = _found("U01")
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["eng", "ops", "wiki"])
    for block in out.namespaces:
        earlier = {m for r in block.resolved for m in r.member_ids}
        assert earlier == {m.id for m in block.matched_ids if m.kind == CHAT}, block.namespace
    by_ns = {b.namespace: b for b in out.namespaces}
    assert [(r.workspace, r.member_ids) for r in by_ns["ops"].resolved] == [
        ("acme", ["U01"]),
        ("", ["U07"]),
    ]
    assert by_ns["wiki"].resolved == []
