"""The retag of a card owner's copies (`catalog_tags.retag`): pages of copies, one claim
hold, heads read, suite admission, chunk copy and insert per batch of those that differ,
each rewritten row its head's but for its version, tags and stamp, a writer's own tags
kept off the stamp, a busy hold tried again in halves, a copy a suite holds left for
the next pass, a budget cut, a batch bound or a page bound that saves the cursor, a
moved card that starts the scan over, an unfenced owner's second scan of a new digest,
and the state the owner is left with."""

from __future__ import annotations

import asyncio
import contextlib
import json
import math
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime
from typing import Any

import pytest

from server.code.app.index.pass_budget import PassBudget
from server.core.errors import BackendUnavailableError
from server.core.hashing import sha256_document_text
from server.core.pg_lease import PublicationPending
from server.knowledge.app import catalog_tags as ct
from server.knowledge.app import suite_checks
from server.knowledge.domain import access_list
from server.knowledge.domain.card_tag_state import Cursor, OwnerState
from server.knowledge.domain.card_tags import Wanted
from server.knowledge.domain.document_gate import DocumentAdmission, Pair, decide
from server.knowledge.domain.source_fields import CATALOG_TAGS_KEY
from server.knowledge.domain.sources import (
    MIRRORED_ACCESS,
    REPO_DOCUMENTS_ACTOR,
    SYNC_WORKER_ACTOR,
    KnowledgeSource,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store.catalog import CopyRow
from server.knowledge.store.documents import DOCUMENT_COLUMNS, DocumentRow
from server.knowledge.store.pg_documents import HeadMoved

ORG, NS = "acme", "support"
SRC = KnowledgeSource(org=ORG, namespace=NS, name="decks", kind="gdrive", source_id="id-d")
OWNER = ct.source_owner(SRC)
assert OWNER is not None
TAG = "source:decks"
TITLE, TEXT = "Deck", "# Deck\n"
SHA = sha256_document_text(f"{TITLE}\n{TEXT}")
T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
WANT = Wanted(admin=("team:support",), prefixes=("created:", "author:"), card_version=4)
FAILED = suite_checks.Checks(
    suite="decks", revision=2, state="failed", passed=1, failed=1, unavailable=0, required=True
)
# A copy only its owner reads, as a connected source writes it into its namespace's mirror.
MIRRORED = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="decks",
    kind="gdrive",
    source_id="id-d",
    access=MIRRORED_ACCESS,
    credential_mode="connected",
    mirror="acl-0123456789abcdef01234567",
)
OWNED = access_list.to_json(access_list.AccessList(owner="ana"))
# What a rewrite sets; every other column is its head's.
REWRITTEN = {"version", "tags", "metadata", "content_sha256"}


def _doc(
    uri: str,
    *tags: str,
    actor: str = SYNC_WORKER_ACTOR,
    meta: Any = None,
    owned_by: str = TAG,
    **over: Any,
) -> DocumentRow:
    return DocumentRow(
        **{
            "org": ORG,
            "namespace": NS,
            "source_uri": uri,
            "doc_id": uri,
            "title": TITLE,
            "content": TEXT,
            "content_sha256": SHA,
            "tags": ["source-kind:design_doc", owned_by, *tags],
            "metadata": json.dumps(meta or {}),
            "version": 3,
            "revision": 2,
            "ingested_at": T0,
            "actor": actor,
            "change_note": "first draft",
            "protected_by": "ana",
            **over,
        }
    )


class _World:
    """The copies a page proposes and the heads read under the claims, what the claims,
    the suites and the store answer, and what the retag wrote."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, *docs: DocumentRow, owner: ct.Owner = OWNER
    ) -> None:
        self.docs = {d.source_uri: d for d in docs}
        self.busy: set[str] = set()  # held by a person's write
        self.covered: set[str] = set()  # a required suite holds their text
        self.store_error: BaseException | None = None
        self.holds: list[list[str]] = []
        self.pages: list[str] = []
        self.admitted: list[list[str]] = []
        self.edits: list[list[tuple[str, list[str], dict[str, Any]]]] = []
        self.rows: list[Any] = []  # every row a store was asked to write
        self.states: list[dict[str, Any]] = []

        async def copy_page(org: str, ns: str, **kw: Any) -> list[CopyRow]:
            assert (ns, kw["tag"], kw["actor"]) == (*owner.copies, owner.actor)
            self.pages.append(kw["after"])
            uris = sorted(u for u in self.docs if u > kw["after"])[: kw["limit"]]
            return [self._proposed(self.docs[u]) for u in uris]

        @contextlib.asynccontextmanager
        async def claim_sources(
            org: str, ns: str, uris: Sequence[str], *, wait_s: float
        ) -> AsyncIterator[bool]:
            assert wait_s == 0
            self.holds.append(list(uris))
            yield not set(uris) & self.busy

        async def get_many_by_uris(org: str, ns: str, uris: list[str], **kw: Any) -> Any:
            assert kw == {"include_superseded": True, "own_write": True}
            return [self.docs[u] for u in uris if u in self.docs]

        async def admit(org: str, ns: str, entries: Any) -> DocumentAdmission:
            pairs: list[Pair] = list(entries)
            self.admitted.append([uri for uri, _ in pairs])
            checks = {pair: FAILED for pair in pairs if pair[0] in self.covered}
            return decide(org, ns, pairs, checks, {uri: "f" * 64 for uri, _ in checks})

        async def store_edits(
            lives: Any, rows: Any, admission: Any, *, route: str, actor: str
        ) -> None:
            assert (route, actor) == (ct.ROUTE, owner.actor)
            for row in rows:
                assert admission.admits(row)
            self.rows += rows
            self.edits.append(
                [(r["source_uri"], list(r["tags"]), json.loads(r["metadata"])) for r in rows]
            )
            if self.store_error is not None:
                raise self.store_error
            for live, row in zip(lives, rows, strict=True):
                assert row["content_sha256"] == live.content_sha256 and row["version"] > 3
                self.docs[live.source_uri] = live.model_copy(
                    update={"tags": list(row["tags"]), "metadata": row["metadata"]}
                )

        async def write_owner_state(org: str, ns: str, key: str, detail: Any) -> None:
            assert (org, ns, key) == (ORG, *owner.state_at)
            self.states.append(detail)

        monkeypatch.setattr(catalog_store, "copy_page", copy_page)
        monkeypatch.setattr(catalog_store, "write_owner_state", write_owner_state)
        monkeypatch.setattr(ct.source_claims, "claim_sources", claim_sources)
        monkeypatch.setattr(ct.documents, "get_many_by_uris", get_many_by_uris)
        monkeypatch.setattr(ct.document_gate, "admit", admit)
        monkeypatch.setattr(ct.writes, "store_edits", store_edits)

    @staticmethod
    def _proposed(doc: DocumentRow) -> CopyRow:
        meta = json.loads(doc.metadata or "{}")
        return CopyRow(
            uri=doc.source_uri,
            tags=list(doc.tags),
            stamped=list(meta.get(CATALOG_TAGS_KEY) or []),
            facts={k: str(meta.get(k) or "") for k in ("source_created_at", "source_author")},
        )

    def written(self) -> list[str]:
        return [uri for batch in self.edits for uri, _, _ in batch]


def _budget(seconds: float = 600.0) -> PassBudget:
    now = time.monotonic()
    return PassBudget(now, now + seconds)


def _retag(
    state: OwnerState | None = None,
    budget: PassBudget | None = None,
    owner: ct.Owner = OWNER,
    **kw: Any,
) -> ct.RetagResult:
    return asyncio.run(ct.retag(owner, WANT, state, budget or _budget(), **kw))


def test_every_copy_that_differs_is_rewritten_once_with_its_text_and_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created = {"source_created_at": "2026-01-02T00:00:00+00:00"}
    world = _World(
        monkeypatch,
        _doc("doc://a", meta=created),
        _doc("doc://b", "team:support", meta={CATALOG_TAGS_KEY: ["team:support"]}),  # current
        _doc("doc://c", actor="ada"),  # another writer's by the time the claim holds it
        _doc("doc://d", "team:old", "mine:keep", meta={CATALOG_TAGS_KEY: ["team:old"]}),
    )
    out = _retag()
    assert (out.rewritten, out.busy, out.pending) == (2, 0, False)
    assert world.holds == [["doc://a", "doc://c", "doc://d"]]  # one hold for the batch
    assert world.admitted == [["doc://a", "doc://d"]]
    ((a, d),) = world.edits
    assert a == (
        "doc://a",
        ["source-kind:design_doc", TAG, "created:2026-01", "team:support"],
        {**created, CATALOG_TAGS_KEY: ["team:support"]},  # a facet's prefix finds it
    )
    assert d[1] == ["source-kind:design_doc", TAG, "mine:keep", "team:support"]
    (state,) = world.states
    assert state["digest"] == WANT.digest and state["card_version"] == 4
    assert state["pending"] is False and state["cursor"] is None and state["checked_at"]
    # The next scan finds nothing to write.
    world.edits.clear()
    again = _retag(OwnerState.parse(state))
    assert again.rewritten == 0 and world.edits == []


def test_a_rewritten_row_is_its_heads_but_for_its_version_tags_and_stamp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy keeps every column of its head, its permission list among them: a copy
    only its owner reads still reads for them, and for no one else."""
    owner = ct.source_owner(MIRRORED)
    assert owner is not None
    mirror, tag = owner.copies
    head = _doc(
        "doc://a",
        meta={"source_created_at": "2026-01-02T00:00:00+00:00"},
        owned_by=tag,
        namespace=mirror,
        access_json=OWNED,
    )
    world = _World(monkeypatch, head, owner=owner)
    _retag(owner=owner)
    [row] = world.rows
    assert set(row) == set(DOCUMENT_COLUMNS)
    kept = {c: row[c] for c in DOCUMENT_COLUMNS if c not in REWRITTEN}
    assert kept == {c: getattr(head, c) for c in kept}
    assert row["content_sha256"] == head.content_sha256 and row["version"] > head.version
    owned = access_list.from_json(row["access_json"])
    assert access_list.allows(owned, subject="ana", canonical_owner="ana")
    assert not access_list.allows(owned, subject="bo", canonical_owner="ana")


def test_an_ingested_document_is_no_copy_and_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, _doc("doc://a", ingestion_id="job-1"), _doc("doc://b"))
    out = _retag()
    assert world.written() == ["doc://b"] and out.rewritten == 1


def test_a_batch_is_at_most_the_bound_and_a_page_at_most_its_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ct, "RETAG_BATCH", 2)
    monkeypatch.setattr(ct, "SCAN_PAGE", 3)
    world = _World(monkeypatch, *(_doc(f"doc://{n}") for n in "abcde"))
    out = _retag()
    assert out.rewritten == 5
    assert world.pages == ["", "doc://c"]
    assert [len(h) for h in world.holds] == [2, 1, 2]


def test_a_busy_hold_is_tried_again_in_halves_and_leaves_the_owner_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, _doc("doc://a"), _doc("doc://b"), _doc("doc://c"))
    world.busy.add("doc://b")
    out = _retag()
    assert world.holds == [
        ["doc://a", "doc://b", "doc://c"],
        ["doc://a"],
        ["doc://b", "doc://c"],
        ["doc://b"],
        ["doc://c"],
    ]
    assert world.written() == ["doc://a", "doc://c"]
    assert (out.rewritten, out.busy, out.pending) == (2, 1, True)
    assert world.states[-1]["pending"] is True and world.states[-1]["cursor"] is None


def test_one_busy_copy_of_a_full_batch_costs_a_few_holds_not_one_per_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uris = [f"doc://{n:03}" for n in range(ct.RETAG_BATCH)]
    world = _World(monkeypatch, *(_doc(u) for u in uris))
    world.busy.add(uris[77])
    out = _retag()
    assert (out.rewritten, out.busy) == (ct.RETAG_BATCH - 1, 1)
    # Past the batch's own hold, two for each halving down to the busy copy, and one
    # write for the free half of each.
    halvings = (len(world.holds) - 1) // 2
    assert halvings <= math.ceil(math.log2(ct.RETAG_BATCH)) and len(world.edits) == halvings


def test_a_copy_a_required_suite_holds_is_left_and_the_rest_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, _doc("doc://a"), _doc("doc://b"))
    world.covered.add("doc://a")
    out = _retag()
    assert world.written() == ["doc://b"]
    assert (out.rewritten, out.busy, out.pending) == (1, 1, True)


def test_a_head_another_writer_moved_is_the_next_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, _doc("doc://a"))
    world.store_error = HeadMoved("doc://a")
    out = _retag()
    assert (out.rewritten, out.busy, out.pending) == (0, 1, True)


def test_a_publication_left_to_the_worker_counts_as_rewritten(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A row committed for the delivery worker to publish is stored: nothing is left owed."""
    world = _World(monkeypatch, _doc("doc://a"))
    world.store_error = PublicationPending()
    out = _retag()
    assert (out.rewritten, out.busy, out.pending) == (1, 0, False)


def test_a_store_failure_stops_the_scan_and_records_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(monkeypatch, _doc("doc://a"))
    world.store_error = BackendUnavailableError("the retagged chunks did not all land")
    with pytest.raises(BackendUnavailableError):
        _retag()
    assert world.states == []


def test_a_budget_cut_saves_the_cursor_and_the_next_scan_goes_on_from_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ct, "RETAG_BATCH", 1)
    world = _World(monkeypatch, _doc("doc://a"), _doc("doc://b"))
    calls = iter([False, True])  # the page's start, then out of time after one batch
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: next(calls, True))
    out = _retag()
    assert (out.rewritten, out.pending) == (1, True)
    state = world.states[-1]
    assert state["cursor"] == {"namespace": NS, "uri": "doc://a"}
    assert state["checked_at"] is None  # no scan ended yet
    monkeypatch.setattr(PassBudget, "exhausted", lambda self: False)
    world.pages.clear()
    again = _retag(OwnerState.parse(state))
    assert world.pages == ["doc://a"] and again.rewritten == 1 and not again.pending
    assert world.states[-1]["cursor"] is None


def test_a_bound_on_batches_saves_the_cursor_after_the_last_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A sync turn's retag writes one batch and leaves the rest for its next turn."""
    monkeypatch.setattr(ct, "RETAG_BATCH", 2)
    world = _World(monkeypatch, *(_doc(f"doc://{n}") for n in "abcde"))
    out = _retag(batches=1)
    assert world.written() == ["doc://a", "doc://b"] and out.pending
    assert world.states[-1]["cursor"] == {"namespace": NS, "uri": "doc://b"}
    again = _retag(OwnerState.parse(world.states[-1]), batches=1)
    assert world.written()[2:] == ["doc://c", "doc://d"] and again.pending
    last = _retag(OwnerState.parse(world.states[-1]), batches=1)
    assert world.written()[4:] == ["doc://e"]
    assert last.pending  # the bound was reached on the last batch: the next turn ends it
    end = _retag(OwnerState.parse(world.states[-1]), batches=1)
    assert not end.pending and world.states[-1]["cursor"] is None


def test_a_bound_on_pages_stops_a_scan_of_current_copies_and_the_next_goes_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirror whose copies are all current, due for its full check: a sync turn's scan
    stops at its page bound however much time is left, writing nothing."""
    monkeypatch.setattr(ct, "SCAN_PAGE", 2)
    current = {CATALOG_TAGS_KEY: ["team:support"]}
    world = _World(
        monkeypatch, *(_doc(f"doc://{n}", "team:support", meta=current) for n in "abcde")
    )
    stale = OwnerState(digest=WANT.digest, card_version=4, checked_at=T0)
    out = _retag(stale, pages=2)
    assert world.pages == ["", "doc://b"] and world.edits == [] and out.pending
    state = world.states[-1]
    assert state["cursor"] == {"namespace": NS, "uri": "doc://d"}
    assert state["checked_at"] == T0.isoformat()  # the full check has not ended
    world.pages.clear()
    end = _retag(OwnerState.parse(state), pages=2)
    assert world.pages == ["doc://d"] and not end.pending
    assert world.states[-1]["cursor"] is None


def test_an_unfenced_owners_first_scan_of_a_digest_leaves_one_more_owed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A repository set's writers hold no lease the visit takes: a write that stamped from
    the card cached before the edit may store its copy after the first scan passed it, so
    a second scan follows; a source's first scan, under the lease its writers hold, is the
    last."""
    repo = ct.repository_owner(ORG, NS, "r1")
    docs = [_doc(f"doc://{n}", actor=REPO_DOCUMENTS_ACTOR, owned_by="repo:r1") for n in "ab"]
    world = _World(monkeypatch, *docs, owner=repo)
    first = _retag(owner=repo)
    assert first.rewritten == 2 and first.pending
    assert world.states[-1]["pending"] is True and world.states[-1]["cursor"] is None
    # A copy stored from the cached card after the first scan passed it.
    world.docs["doc://a"] = docs[0]
    second = _retag(OwnerState.parse(world.states[-1]), owner=repo)
    assert second.rewritten == 1 and not second.pending
    assert world.states[-1]["pending"] is False


def test_an_unfenced_owners_owed_scan_survives_a_cut(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ct, "RETAG_BATCH", 1)
    repo = ct.repository_owner(ORG, NS, "r1")
    docs = [_doc(f"doc://{n}", actor=REPO_DOCUMENTS_ACTOR, owned_by="repo:r1") for n in "ab"]
    world = _World(monkeypatch, *docs, owner=repo)
    _retag(owner=repo, batches=1)
    assert world.states[-1]["rescan"] is True and world.states[-1]["cursor"]
    ended = _retag(OwnerState.parse(world.states[-1]), owner=repo)
    assert ended.pending and world.states[-1]["rescan"] is False
    again = _retag(OwnerState.parse(world.states[-1]), owner=repo)
    assert not again.pending and again.rewritten == 0


def test_a_tag_the_writer_gave_itself_stays_off_the_stamp_and_on_the_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A worker's own `team:support`, which the card lists too, is no card tag: no rewrite
    lists it, and a card that drops it leaves it on the copy."""
    world = _World(monkeypatch, _doc("doc://a", "team:support"))
    _retag()
    assert world.holds == [] and world.edits == []  # its own tag: nothing to stamp
    dropped = Wanted(prefixes=WANT.prefixes, card_version=5)
    asyncio.run(ct.retag(OWNER, dropped, None, _budget()))
    assert world.edits == [] and "team:support" in world.docs["doc://a"].tags


def test_a_cursor_of_another_digest_starts_over(monkeypatch: pytest.MonkeyPatch) -> None:
    world = _World(monkeypatch, _doc("doc://a"), _doc("doc://b"))
    stale = OwnerState(digest="other", pending=True, cursor=Cursor(NS, "doc://a"))
    _retag(stale)
    assert world.pages == [""]
    assert world.written() == ["doc://a", "doc://b"]


def test_a_cursor_in_another_namespace_starts_over(monkeypatch: pytest.MonkeyPatch) -> None:
    """A mirrored source whose mirror changed: the cursor names the old mirror's copies."""
    world = _World(monkeypatch, _doc("doc://a"), _doc("doc://b"))
    old = Cursor("acl-old", "doc://a")
    _retag(OwnerState(digest=WANT.digest, card_version=4, pending=True, cursor=old))
    assert world.pages == [""]


def test_a_cursor_of_another_card_version_starts_over(monkeypatch: pytest.MonkeyPatch) -> None:
    """A card edited and then undone within the cache window keeps its digest, and a
    copy before the cursor may carry the tags of the version between."""
    between = {CATALOG_TAGS_KEY: ["team:between"]}
    world = _World(
        monkeypatch,
        _doc("doc://a", "team:between", meta=between),
        _doc("doc://b", "team:support", meta={CATALOG_TAGS_KEY: ["team:support"]}),
    )
    stale = OwnerState(
        digest=WANT.digest, card_version=3, pending=True, cursor=Cursor(NS, "doc://a")
    )
    out = _retag(stale)
    assert world.pages == [""] and world.written() == ["doc://a"] and not out.pending
    assert world.docs["doc://a"].tags == ["source-kind:design_doc", TAG, "team:support"]
    assert world.states[-1]["card_version"] == 4
