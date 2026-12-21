"""What a person preview lists beyond meetings and chats: a written thread's documents with
the person's role in each, an edit the source credits to another author, a source whose
items name authors by an account no map keys, a repository's change-history rows by the
person's login, counted under the org bound, a history read elsewhere answered as not
searched, and suggestions that never name a bot. CH-free."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from server.core.errors import ValidationError
from server.erasure.app import speaker_preview as sp
from server.erasure.domain import speaker_match as sm
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.discussion import Participant
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings
from tests.unit.test_speaker_preview import (
    ORG,
    ORG_ADMIN,
    Doc,
    World,
    _ids,
    _preview,
    install_world,
)

NOW = datetime(2026, 12, 1, tzinfo=UTC)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    return install_world(monkeypatch)


def _source(name: str, kind: str, ns: str = "eng") -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG, namespace=ns, name=name, kind=kind, source_id=f"src-{ns}-{name}"
    )


def _issue(uri: str, people: tuple[Participant, ...], turns: list[tuple[str, int, str]]) -> Doc:
    return Doc(
        ns="eng",
        uri=uri,
        title="Billing export",
        participants=[],
        people=people,
        turns=turns,
        kind="chat",
        item_type="issue_thread",
        sources=("Tracker",),
    )


ANA = Participant("Ana Ruiz", "ana@acme.com", "")
BEN = Participant("Ben", "ben@acme.com", "")


async def test_a_written_threads_documents_carry_the_persons_role(world: World) -> None:
    world.docs = [
        _issue("issue://1", (ANA, BEN), [("Ana Ruiz", 0, "export drops rows"), ("Ben", 1, "ok")]),
        _issue("issue://2", (BEN, ANA), [("Ben", 0, "export is slow"), ("Ana Ruiz", 1, "agreed")]),
    ]
    out = await _preview(world)
    roles = {d.source_uri: d.role for d in out.namespaces[0].documents}
    assert roles == {"issue://1": "authored", "issue://2": "commented"}


async def test_a_mail_thread_the_person_only_received_claims_no_written_role(
    world: World,
) -> None:
    """Fails when a thread the person is only a recipient of is answered as theirs to have
    commented on: a mail thread lists every visible recipient as a participant."""
    world.docs = [
        Doc(
            ns="eng",
            uri="mail://thread/1",
            title="Quarterly numbers",
            participants=[],
            people=(BEN, ANA),
            turns=[("Ben", 0, "the numbers are attached")],
            kind="chat",
            item_type="email_thread",
            sources=("Mail",),
        )
    ]
    out = await _preview(world)
    [doc] = out.namespaces[0].documents
    assert (doc.role, doc.participant_only, doc.turns) == ("participant", True, 0)


async def test_an_edit_the_source_credits_to_another_author_is_a_line_and_stays(
    world: World,
) -> None:
    edited = Participant("Ana Ruiz", "ana@acme.com", "", edits_unattributed=True)
    world.docs = [
        Doc(
            ns="eng",
            uri="wiki://page/1",
            title="Runbook",
            participants=[],
            people=(BEN, edited),
            turns=[("Ben", 0, "restart the export worker first")],
            kind="chat",
            item_type="other_document",
            sources=("Wiki",),
        )
    ]
    out = await _preview(world)
    [block] = out.namespaces
    assert block.documents == []
    [line] = block.unchecked
    assert (line.reason, line.source_name, line.documents) == ("edits_unattributed", "Wiki", 1)
    assert "credits each edit to the passage's author" in line.hint


async def test_a_document_holding_the_persons_own_passage_is_listed_and_not_counted(
    world: World,
) -> None:
    """Fails when a listed document, which holds a passage of the person's beside their
    edit of another's, is also counted as holding only their edits."""
    edited = Participant("Ana Ruiz", "ana@acme.com", "", edits_unattributed=True)
    world.docs = [
        Doc(
            ns="eng",
            uri="wiki://page/2",
            title="Runbook",
            participants=[],
            people=(BEN, edited),
            turns=[("Ben", 0, "restart the worker"), ("Ana Ruiz", 1, "then clear the queue")],
            kind="chat",
            item_type="other_document",
            sources=("Wiki",),
        )
    ]
    out = await _preview(world)
    [block] = out.namespaces
    assert [d.source_uri for d in block.documents] == ["wiki://page/2"]
    assert [u.reason for u in block.unchecked] == []


@pytest.mark.parametrize("kind", ["linear", "notion"])
async def test_a_source_whose_items_name_unresolved_accounts_is_one_line(
    world: World, kind: str
) -> None:
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Work"): kind}, frozenset(), served=(_source("Work", kind),)
    )
    out = await _preview(world)
    [line] = out.namespaces[0].unchecked
    assert (line.reason, line.source_name, line.documents) == ("no_author_ids", "Work", None)
    assert line.hint.endswith(
        "Add the name as it appears there, or pick one Loom suggests, to search them."
    )
    # A name finds what a name can; the line is about emails and ids.
    out = await _preview(world, identifiers=_ids(speaker_names=["Ana Ruiz"]))
    assert out.namespaces[0].unchecked == []


async def test_a_source_whose_items_name_unresolved_accounts_suggests_its_labels(
    world: World,
) -> None:
    """Fails when a source no email or id can search is left out of the suggestions: its
    items keep their authors' names, so a label that resembles the person finds them."""
    world.sources = docs.SpeakerSources(
        ORG, (), {("eng", "Work"): "linear"}, frozenset(), served=(_source("Work", "linear"),)
    )
    named = Participant("Ana Ruiz", "", "")  # an author kept by name alone
    world.docs = [_issue("issue://9", (named,), [("Ana Ruiz", 0, "export drops rows")])]
    world.labels = [docs.LabelCount("source:Work", "name:ana ruiz", 4, "issue://9")]
    out = await _preview(world)
    assert [s.label for s in out.namespaces[0].name_suggestions] == ["Ana Ruiz"]


async def test_a_first_comment_on_an_issue_with_an_empty_body_makes_no_author(
    world: World,
) -> None:
    """Fails when the first turn of an issue whose body is empty, a comment, makes its
    writer the issue's author: the map lists the author first and holds no body turn."""
    world.docs = [
        _issue("issue://3", (BEN, ANA), [("Ana Ruiz", 1, "seen on staging too")]),
        _issue("issue://4", (ANA, BEN), [("Ana Ruiz", 0, "steps to reproduce below")]),
    ]
    out = await _preview(world)
    roles = {d.source_uri: d.role for d in out.namespaces[0].documents}
    assert roles == {"issue://3": "commented", "issue://4": "authored"}


def _rows(world: World, ns: str, login: str, n: int, kind: str = "change") -> None:
    world.code_rows.setdefault(ns, []).extend(
        (login, {"number": i + 1, "row_kind": kind, "time": NOW - timedelta(hours=i)})
        for i in range(n)
    )


async def test_a_repository_namespace_lists_the_logins_rows_newest_first(world: World) -> None:
    world.discussion = ["code-app"]
    world.admin_of = {"code-app"}
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "Octo-Ana", 2)
    _rows(world, "code-app", "someone-else", 3, kind="issue")
    out = await _preview(
        world, namespaces=["code-app"], identifiers=_ids(upstream_ids=["github:octo-ana"])
    )
    [block] = out.namespaces
    assert [(r.repository, r.number, r.row_kind) for r in block.code_rows] == [
        ("acme/app", 1, "change"),
        ("acme/app", 2, "change"),
    ]
    # The login as the history writes it.
    assert [(m.kind, m.id, m.step) for m in block.matched_ids] == [
        ("github", "Octo-Ana", "supplied")
    ]
    assert not out.leads_with_unchecked


async def test_rows_past_the_bound_are_counted(world: World) -> None:
    world.admin_of = {"code-app"}
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "octo-ana", 1003)
    out = await _preview(
        world, namespaces=["code-app"], identifiers=_ids(upstream_ids=["github:octo-ana"])
    )
    [block] = out.namespaces
    assert (len(block.code_rows), block.code_rows_more, out.truncated) == (1000, 3, True)


async def test_a_login_is_matched_only_in_its_repositorys_namespace(world: World) -> None:
    world.discussion = ["eng", "code-app"]
    world.admin_of = {"eng", "code-app"}
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "octo-ana", 1)
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["eng", "code-app"],
        identifiers=_ids(emails=["ana@acme.com"], upstream_ids=["github:octo-ana"]),
    )
    by_ns = {b.namespace: b for b in out.namespaces}
    assert [r.number for r in by_ns["code-app"].code_rows] == [1]
    assert [(m.id, m.step) for m in by_ns["code-app"].matched_ids] == [("octo-ana", "supplied")]
    assert by_ns["eng"].code_rows == [] and by_ns["eng"].matched_ids == []


async def test_every_namespace_adds_the_repositories_in_view_holding_the_logins_rows(
    world: World,
) -> None:
    """Fails when `["*"]` leaves out a repository namespace with the person's rows and no
    discussion, or adds one hidden from the requester or of another forge."""
    world.discussion = ["eng"]
    world.hidden = ["code-closed"]
    world.repositories = {"code-app": "acme/app", "code-closed": "acme/closed"}
    for ns in ("code-app", "code-closed", "code-forge"):
        _rows(world, ns, "octo-ana", 1)
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        identifiers=_ids(emails=["ana@acme.com"], upstream_ids=["github:octo-ana"]),
    )
    assert [b.namespace for b in out.namespaces] == ["code-app", "eng"]
    assert [r.repository for r in out.namespaces[0].code_rows] == ["acme/app"]
    # The read is bound to the repository namespaces: another forge's is never read.
    assert world.code_namespaces_asked == [["code-app", "code-closed"]]


async def test_a_history_read_elsewhere_than_the_code_host_is_answered_as_not_searched(
    world: World,
) -> None:
    """Fails when a repository whose change history names its authors by another forge's
    accounts or the commits' author names reads as holding nothing of the person's: named,
    its block says the history was not searched; under `["*"]` each such namespace in the
    requester's view is searched for that line, and one hidden from them is not."""
    world.admin_of = {"code-forge"}
    world.elsewhere = {
        "code-forge": ("acme/forge", "forgejo"),
        "code-log": ("acme/log", "git"),
        "code-hidden": ("acme/hidden", "forgejo"),
    }
    logins = _ids(upstream_ids=["github:octo-ana"])
    out = await _preview(world, namespaces=["code-forge"], identifiers=logins)
    [block] = out.namespaces
    [line] = block.unchecked
    assert (line.source_name, line.documents, line.reason) == ("acme/forge", None, "no_author_ids")
    assert "Forgejo accounts" in line.hint
    assert (block.code_rows, block.matched_ids, out.leads_with_unchecked) == ([], [], True)
    # Without a login nothing was asked of its history.
    out = await _preview(world, namespaces=["code-forge"], identifiers=_ids(emails=["a@acme.com"]))
    assert out.namespaces[0].unchecked == []
    world.hidden = ["code-hidden"]
    out = await _preview(world, caller=ORG_ADMIN, namespaces=["*"], identifiers=logins)
    lines = {b.namespace: [u.source_name for u in b.unchecked] for b in out.namespaces}
    assert lines == {"code-forge": ["acme/forge"], "code-log": ["acme/log"], "eng": []}
    [log] = [u for b in out.namespaces for u in b.unchecked if u.source_name == "acme/log"]
    assert "the commits' author names" in log.hint


async def test_every_namespace_with_no_repository_reads_no_change_history(world: World) -> None:
    _rows(world, "code-forge", "octo-ana", 1)
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        identifiers=_ids(upstream_ids=["github:octo-ana"]),
    )
    assert [b.namespace for b in out.namespaces] == ["eng"]
    assert world.code_namespaces_asked == []


async def test_repository_namespaces_count_under_the_org_bound(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when `["*"]` adds the repository namespaces holding the person's rows past
    `erasure_preview_org_max_namespaces`: the preview would search more namespaces than
    the setting allows."""
    monkeypatch.setattr(settings, "erasure_preview_org_max_namespaces", 2)
    world.discussion = ["eng", "ops"]
    world.repositories = {"code-app": "acme/app"}
    _rows(world, "code-app", "octo-ana", 1)
    with pytest.raises(ValidationError) as refused:
        await _preview(
            world,
            caller=ORG_ADMIN,
            namespaces=["*"],
            identifiers=_ids(upstream_ids=["github:octo-ana"]),
        )
    assert refused.value.extra == {"reason": "preview_org_too_large"}
    # At the bound with no repository past it, the preview runs.
    world.code_rows = {}
    out = await _preview(
        world,
        caller=ORG_ADMIN,
        namespaces=["*"],
        identifiers=_ids(upstream_ids=["github:octo-ana"]),
    )
    assert [b.namespace for b in out.namespaces] == ["eng", "ops"]


async def test_a_bot_among_the_top_labels_leaves_the_list_as_long_as_it_can_be(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the list is cut to its bound before the bots are dropped: a bot ranked
    first would leave one suggestion fewer than the labels allow."""
    monkeypatch.setattr(sm, "MAX_SUGGESTIONS", 1)
    monkeypatch.setattr(sp, "SUGGESTIONS_SAMPLED", 2)
    bot = Participant("Ana Bot", "", "B1", non_human=True)
    ana = Participant("Ana Ruiz", "", "")
    world.docs = [
        Doc(
            ns="eng",
            uri="zoom://1/b",
            title="Standup",
            participants=[],
            people=(bot, ana),
            turns=[("Ana Bot", 0, "reminder: notes are due"), ("Ana Ruiz", 1, "on it")],
        )
    ]
    world.counts = {"eng": {"source:Weekly": {"no_emails": 1}}}
    world.labels = [
        docs.LabelCount("source:Weekly", "name:ana bot", 9, "zoom://1/b"),
        docs.LabelCount("source:Weekly", "name:ana ruiz", 1, "zoom://1/b"),
    ]
    out = await _preview(world, identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana"]))
    assert [s.label for s in out.namespaces[0].name_suggestions] == ["Ana Ruiz"]


@pytest.mark.parametrize("non_human", [True, False])
async def test_a_bot_is_never_suggested(world: World, non_human: bool) -> None:
    """Fails when a label that resembles the person is suggested though its participant is
    a bot: it would be added as a name of the person."""
    bot = Participant("Ana Bot", "", "B1", non_human=non_human)
    world.docs = [
        Doc(
            ns="eng",
            uri="zoom://1/b",
            title="Standup",
            participants=[],
            people=(bot, BEN),
            turns=[("Ana Bot", 0, "reminder: standup notes are due"), ("Ben", 1, "thanks")],
        )
    ]
    world.counts = {"eng": {"source:Weekly": {"no_emails": 1}}}
    world.labels = [docs.LabelCount("source:Weekly", "name:ana bot", 1, "zoom://1/b")]
    out = await _preview(world, identifiers=_ids(emails=["ana@acme.com"], speaker_names=["Ana"]))
    labels = [s.label for s in out.namespaces[0].name_suggestions]
    assert labels == ([] if non_human else ["Ana Bot"])
