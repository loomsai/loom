"""A source's `repo`: what add and update store and echo, a repository the caller cannot
read refused as an unknown one is, an update that does not name it keeping the stored
one, and the sync turn's retag of the documents the source wrote, each under its claim
and the required suites' admission of the row it stores, over the in-memory registry of
the source ops' tests."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.repo_scope import Repository
from server.core.errors import BackendUnavailableError, BadConfigError
from server.core.hashing import sha256_document_text
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_sources import (
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import document_gate, source_retag, source_sync, suite_checks
from server.knowledge.app import sources as app
from server.knowledge.domain.document_gate import DocumentAdmission, Pair, decide
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource, home
from server.knowledge.store.documents import DocumentRow
from server.memory.domain.suite_gate import SUITES_UNREAD
from tests.unit.test_knowledge_sources import NS, ORG, _add, _after_first_read, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

BILLING = Repository("0123456789", "acme/billing", "acme-billing")
PAYMENTS = Repository("abcdef0123", "acme/payments", "acme-payments")
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)


@pytest.fixture
def readable(monkeypatch: pytest.MonkeyPatch) -> dict[str, Repository]:
    """The repositories the caller reads, by every name `readable_repo` takes."""
    known: dict[str, Repository] = {}

    async def readable_repo(org: str, ref: str) -> Repository | None:
        return known.get(ref)

    monkeypatch.setattr(app, "readable_repo", readable_repo)
    return known


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _stored(fake: _Store) -> KnowledgeSource:
    return fake.rows[(ORG, NS, "design-decks")]


def test_add_and_update_store_the_repository_id_and_echo_it(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    readable.update({BILLING.name: BILLING, PAYMENTS.name: PAYMENTS})
    out = asyncio.run(app.handle_knowledge_source_add(_add(repo=BILLING.name)))
    assert (out.repo, _stored(fake).repo) == (BILLING.repo_id, BILLING.repo_id)
    listed = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    assert [s.repo for s in listed.sources] == [BILLING.repo_id]
    probes = len(fake.probes)
    moved = asyncio.run(app.handle_knowledge_source_update(_update(repo=PAYMENTS.name)))
    assert (moved.repo, _stored(fake).repo) == (PAYMENTS.repo_id, PAYMENTS.repo_id)
    assert len(fake.probes) == probes  # a switch alone probes nothing
    same = asyncio.run(app.handle_knowledge_source_update(_update(repo=PAYMENTS.name)))
    assert same.repo == PAYMENTS.repo_id  # an update that changes nothing still echoes it
    cleared = asyncio.run(app.handle_knowledge_source_update(_update(repo="")))
    assert (cleared.repo, _stored(fake).repo) == ("", "")


def test_a_repository_the_caller_cannot_read_is_refused_as_an_unknown_one(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_add(_add(repo="acme/secret")))
    assert str(refused.value) == (
        "repo: acme/secret is unknown to this server, or you cannot read it"
    )
    assert fake.rows == {}
    asyncio.run(app.handle_knowledge_source_add(_add()))
    with pytest.raises(BadConfigError):
        asyncio.run(app.handle_knowledge_source_update(_update(repo="acme/secret")))
    assert _stored(fake).repo == ""


def test_an_update_that_names_no_repository_keeps_the_one_stored_meanwhile(
    fake: _Store, readable: dict[str, Repository]
) -> None:
    """Another call sets `repo` between this update's first read and its write: the
    update writes the source as it found it then, with that repository."""
    asyncio.run(app.handle_knowledge_source_add(_add()))

    async def set_repo(org: str, ns: str, name: str) -> None:
        held = fake.rows[(org, ns, name)]
        fake.rows[(org, ns, name)] = dataclasses.replace(held, repo=PAYMENTS.repo_id)

    _after_first_read(fake, set_repo)
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert (_stored(fake).repo, _stored(fake).mine_decisions) == (PAYMENTS.repo_id, False)
    assert out.repo == PAYMENTS.repo_id


# ---- the sync turn's retag


SOURCE = KnowledgeSource(org=ORG, namespace=NS, name="decks", kind="gdrive", source_id="id-d")
TITLE, TEXT = "Deck", "# Deck\n"
SHA = sha256_document_text(f"{TITLE}\n{TEXT}")  # the hash a document row stores
MOVED = "f" * 64  # the hash of a head another writer stored since the retag read it
# What a required suite says of a text whose recorded results failed.
FAILED = suite_checks.Checks(
    suite="decks", revision=2, state="failed", passed=1, failed=1, unavailable=0, required=True
)


def _doc(uri: str, *tags: str, actor: str = SYNC_WORKER_ACTOR) -> DocumentRow:
    _, tag = home(SOURCE)
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=uri,
        doc_id=uri,
        title=TITLE,
        content=TEXT,
        content_sha256=SHA,
        tags=["source-kind:design_doc", *tags, tag],
        version=3,
        ingested_at=T0,
        actor=actor,
    )


class _Documents:
    """The documents `source_retag` reads, the claims it takes, what the required suites
    say of the text it stores and what it writes. The write applies the store's rule: a
    live row its admission does not name is refused."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *docs: DocumentRow) -> None:
        self.docs = {d.source_uri: d for d in docs}
        self.busy: set[str] = set()
        # The addresses a required suite covers, each text of them answered FAILED, and
        # the hash of a live head the suites' read finds in place of the document's.
        self.covered: set[str] = set()
        self.heads: dict[str, str] = {}
        self.suites_down = False
        self.pending: set[str] = set()  # committed under Postgres, publication cut off
        self.asked: list[list[str]] = []
        self.steps: list[tuple[str, str]] = []
        self.written: list[tuple[dict[str, Any], int]] = []
        self.effects: list[str] = []
        store = source_retag.documents

        async def candidates(org: str, ns: str, **kw: Any) -> list[str]:
            self.asked.append(kw["repo_tags"])
            return sorted(self.docs)

        async def get_one(org: str, ns: str, uri: str) -> DocumentRow | None:
            self.steps.append(("read", uri))
            return self.docs.get(uri)

        async def admit(org: str, ns: str, entries: Any) -> DocumentAdmission:
            pairs: list[Pair] = list(entries)
            self.steps += [("admit", uri) for uri, _ in pairs]
            if self.suites_down:
                raise BackendUnavailableError(SUITES_UNREAD)
            checks = {pair: FAILED for pair in pairs if pair[0] in self.covered}
            heads = {uri: self.heads.get(uri, self.docs[uri].content_sha256) for uri, _ in checks}
            return decide(org, ns, pairs, checks, heads)

        async def insert_one(
            row: dict[str, Any], *, admission: DocumentAdmission, over: int
        ) -> None:
            if row["superseded_at"] is None and not admission.admits(row):
                raise BackendUnavailableError(
                    "the document was not checked against the regression suites"
                )
            uri = row["source_uri"]
            self.steps.append(("write", uri))
            self.written.append((row, over))
            self.docs[uri] = self.docs[uri].model_copy(
                update={"tags": row["tags"], "version": row["version"]}
            )
            if uri in self.pending:
                raise PublicationPending()

        @contextlib.asynccontextmanager
        async def claim(org: str, ns: str, uri: str, *, wait_s: float) -> AsyncIterator[bool]:
            self.steps.append(("claim", uri))
            try:
                yield uri not in self.busy
            finally:
                self.steps.append(("release", uri))

        async def after_publish(ctx: Any) -> None:
            self.effects.append(ctx.source_uri)
            assert ctx.route == source_retag.ROUTE

        monkeypatch.setattr(store, "retag_candidates", candidates)
        monkeypatch.setattr(store, "get_one", get_one)
        monkeypatch.setattr(store, "insert_one", insert_one)
        monkeypatch.setattr(document_gate, "admit", admit)  # the module the retag calls
        monkeypatch.setattr(source_retag.source_claims, "claim_source", claim)
        monkeypatch.setattr(source_retag, "after_publish", after_publish)

    def uris_written(self) -> list[str]:
        return [row["source_uri"] for row, _ in self.written]


def test_a_retag_rewrites_each_owed_document_under_its_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a retag stores a row the required suites' read did not name (the store
    refuses it), reads the suites outside the claim or before the document, or asks them
    about a document that owes no retag."""
    store = _Documents(
        monkeypatch,
        _doc("doc://a", "repo:0123456789"),
        _doc("doc://b", "repo:abcdef0123"),  # tagged meanwhile: owes nothing
        _doc("doc://c", "repo:0123456789", actor="ada"),  # another writer's copy
        _doc("doc://d"),
    )
    want = "repo:abcdef0123"
    assert asyncio.run(source_retag.retag_repository(SOURCE, want, "repo:0123456789"))
    assert store.asked == [[want]]
    rows = {
        r["source_uri"]: (r["tags"], r["version"] > 3, r["content_sha256"], over)
        for r, over in store.written
    }
    tag = home(SOURCE)[1]
    assert rows == {
        "doc://a": (["source-kind:design_doc", want, tag], True, SHA, 3),
        "doc://d": (["source-kind:design_doc", want, tag], True, SHA, 3),
    }
    assert store.effects == ["doc://a", "doc://d"]
    assert [step for step in store.steps if step[1] == "doc://a"] == [
        ("claim", "doc://a"),
        ("read", "doc://a"),
        ("admit", "doc://a"),
        ("write", "doc://a"),
        ("release", "doc://a"),
    ]
    assert [uri for step, uri in store.steps if step == "admit"] == ["doc://a", "doc://d"]


def test_a_retag_is_stored_under_a_required_suite_whose_checks_of_the_text_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row carries its head's title and text: the admission passes the hash the live
    head holds, whatever the suite's results for it say. Fails when the retag asks the
    suites about another hash than its row's, which a failed suite holds."""
    store = _Documents(monkeypatch, _doc("doc://a"), _doc("doc://b"))
    store.covered.update({"doc://a", "doc://b"})
    assert asyncio.run(source_retag.retag_repository(SOURCE, "repo:abcdef0123", ""))
    assert store.uris_written() == ["doc://a", "doc://b"]
    assert [d.tags[1] for d in store.docs.values()] == ["repo:abcdef0123"] * 2


def test_a_document_the_suites_hold_is_not_written_and_the_retag_is_not_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The head moved to another text under a writer that takes no claim, and a required
    suite holds the text the retag read: nothing is stored for that document, nothing is
    raised, and the retag is not reported finished. Fails when the held row reaches the
    store or the page stops at it."""
    store = _Documents(monkeypatch, _doc("doc://a"), _doc("doc://b"))
    store.covered.add("doc://a")
    store.heads["doc://a"] = MOVED
    assert not asyncio.run(source_retag.retag_repository(SOURCE, "repo:abcdef0123", ""))
    assert store.uris_written() == ["doc://b"]  # the rest of the page is written
    assert store.effects == ["doc://b"]
    assert ("admit", "doc://a") in store.steps and ("write", "doc://a") not in store.steps
    assert store.docs["doc://a"].version == 3


def test_a_suite_read_that_fails_stops_the_retag_with_its_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a retag whose suite read failed stores a row, or answers instead of
    raising the refusal the sync turn logs."""
    store = _Documents(monkeypatch, _doc("doc://a"))
    store.suites_down = True
    with pytest.raises(BackendUnavailableError) as refused:
        asyncio.run(source_retag.retag_repository(SOURCE, "repo:abcdef0123", ""))
    assert refused.value.message == SUITES_UNREAD
    assert store.written == [] and store.effects == []
    assert store.steps[-1] == ("release", "doc://a")  # the claim is let go
    # The turn records the retag unfinished and its own record stands.
    monkeypatch.setattr(source_sync, "_repo_tag", lambda src: "")
    turn = source_sync.TurnResult()
    src = dataclasses.replace(SOURCE, repo=PAYMENTS.repo_id)
    asyncio.run(source_sync._retag(src, {}, turn))
    assert turn.repo_applied == source_retag.UNFINISHED and store.written == []


def test_a_retag_committed_and_not_yet_published_is_done_and_leaves_its_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a write can be committed with its publication left
    to the delivery worker. Fails when the retag raises for it, reports the document as
    still owed, or runs the effects of a row that is not published yet."""
    store = _Documents(monkeypatch, _doc("doc://a"), _doc("doc://b"))
    store.pending.add("doc://a")
    assert asyncio.run(source_retag.retag_repository(SOURCE, "repo:abcdef0123", ""))
    assert store.uris_written() == ["doc://a", "doc://b"]
    assert store.effects == ["doc://b"]


def test_a_retag_with_a_busy_document_is_not_done_and_one_owed_nothing_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Documents(monkeypatch, _doc("doc://a", "repo:0123456789"), _doc("doc://b"))
    store.busy.add("doc://a")
    assert not asyncio.run(source_retag.retag_repository(SOURCE, "", "repo:0123456789"))
    assert store.uris_written() == []  # b holds no repository tag
    assert [step for step, _ in store.steps if step == "admit"] == []
    assert asyncio.run(source_retag.retag_repository(SOURCE, "repo:x", "repo:x"))
    assert store.asked == [[]]


@pytest.mark.parametrize(
    ("repo", "detail", "applied"),
    [
        ("", {}, ""),  # never retagged: its documents carry the trunk's tag alone
        (BILLING.repo_id, {"repo_applied": ""}, ""),
        ("", {"repo_applied": f"repo:{BILLING.repo_id}"}, f"repo:{BILLING.repo_id}"),
    ],
)
def test_a_turn_brings_its_documents_to_the_sources_repository_and_records_it(
    monkeypatch: pytest.MonkeyPatch, repo: str, detail: dict[str, str], applied: str
) -> None:
    asked: list[tuple[str, str]] = []

    async def retag(src: KnowledgeSource, wanted: str, was: str) -> bool:
        asked.append((wanted, was))
        return True

    monkeypatch.setattr(source_sync, "_repo_tag", lambda src: "")
    monkeypatch.setattr(source_retag, "retag_repository", retag)
    turn = source_sync.TurnResult()
    src = dataclasses.replace(SOURCE, repo=repo)
    asyncio.run(source_sync._retag(src, {"detail": json.dumps(detail)}, turn))
    wanted = f"repo:{repo}" if repo else ""
    assert (asked, turn.repo_applied) == ([(wanted, applied)], wanted)


def test_a_turn_whose_retag_fails_or_stops_records_it_unfinished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers: list[Any] = [False, RuntimeError("down")]
    asked: list[KnowledgeSource] = []

    async def retag(src: KnowledgeSource, wanted: str, was: str) -> bool:
        asked.append(src)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return bool(answer)

    monkeypatch.setattr(source_sync, "_repo_tag", lambda src: "")
    monkeypatch.setattr(source_retag, "retag_repository", retag)
    src = dataclasses.replace(SOURCE, repo=BILLING.repo_id)
    for _ in range(2):
        turn = source_sync.TurnResult()
        asyncio.run(source_sync._retag(src, {}, turn))
        assert turn.repo_applied == source_retag.UNFINISHED
    mirrored = dataclasses.replace(src, credential_mode="crawl")
    asyncio.run(source_sync._retag(mirrored, {}, source_sync.TurnResult()))
    assert asked == [src, src]  # a source this build does not serve is never retagged


def test_a_setting_put_back_before_its_retag_finished_brings_its_documents_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The setting moves to another repository while a document is busy, then back: the
    document the unfinished retag reached goes back to the first tag on the next turn."""
    billing, payments = f"repo:{BILLING.repo_id}", f"repo:{PAYMENTS.repo_id}"
    store = _Documents(monkeypatch, _doc("doc://a", billing), _doc("doc://b", billing))
    monkeypatch.setattr(source_sync, "_repo_tag", lambda src: "")
    detail = {"repo_applied": billing}

    def turn(repo: str) -> None:
        result = source_sync.TurnResult()
        src = dataclasses.replace(SOURCE, repo=repo)
        asyncio.run(source_sync._retag(src, {"detail": json.dumps(detail)}, result))
        if result.repo_applied is not None:  # as `_write_state` records it
            detail["repo_applied"] = result.repo_applied

    store.busy.add("doc://b")
    turn(PAYMENTS.repo_id)
    assert [d.tags[1] for d in store.docs.values()] == [payments, billing]
    store.busy.clear()
    turn(BILLING.repo_id)
    assert [d.tags[1] for d in store.docs.values()] == [billing, billing]
    assert detail == {"repo_applied": billing}
