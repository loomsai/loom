"""A document as a stewardship target, over an in-memory table and documents built by
the real row builder: what the stored hash a review binds covers, which documents are
targets, and what the head read asks of each store. The server runs the same calls in
tests/integration/test_stewardship.py."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest

from server.core import pg
from server.core.errors import NotFoundError, PreconditionFailedError, ValidationError
from server.knowledge.app import document_reads
from server.knowledge.domain.drafts import OpenRow
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import pg_documents
from server.memory.api.models_stewardship import (
    StewardshipAssignInput,
    StewardshipAssignOutput,
    StewardshipGetInput,
    StewardshipGetOutput,
    StewardshipItem,
    StewardshipListInput,
    StewardshipReviewInput,
)
from server.memory.app import stewardship as app
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.principals import acting_as, principal
from tests.unit.test_stewardship_assign import ANA, NS, ORG, _World
from tests.unit.test_stewardship_assign import world as world  # the table and the grants

URI = "handbook/refunds.md"
TITLE = "Refunds"
TEXT = "A refund is paid within 30 days.\nA manager approves one over 500."


class _Library:
    """The namespace's documents as `loom.documents` holds them: each write is a row of
    the real builder at the next version, and the head read answers what the store's
    read does, without a title or a text."""

    def __init__(self) -> None:
        self.rows: dict[str, documents_repo.DocumentInsertRow] = {}
        self.read: list[list[str]] = []
        # The agents' drafts waiting on the documents, and the reads of them.
        self.drafts: list[OpenRow] = []
        self.drafts_asked: list[list[tuple[str, str]]] = []

    def write(
        self, uri: str = URI, *, title: str = TITLE, content: str = TEXT, **fields: Any
    ) -> str:
        """Store the document's next version and answer the hash its row holds."""
        version = self.rows[uri]["version"] + 1 if uri in self.rows else 1
        row = documents_repo.build_document_row(
            prior=None,
            org=ORG,
            namespace=NS,
            source_uri=uri,
            title=title,
            content=content,
            version=version,
            **fields,
        )
        self.rows[uri] = row
        return row["content_sha256"]

    async def open_rows_for(
        self, org: str, docs: list[tuple[str, str]], *, writer_namespaces: set[str]
    ) -> list[OpenRow]:
        self.drafts_asked.append(docs)
        return [d for d in self.drafts if (d.namespace, d.source_uri) in docs]

    def blank_hash(self, uri: str = URI) -> None:
        """The row as a build that stored no hash left it."""
        self.rows[uri]["content_sha256"] = ""

    async def heads(
        self, org: str, namespace: str, uris: list[str]
    ) -> dict[str, documents_repo.DocumentHead]:
        self.read.append(list(uris))
        assert (org, namespace) == (ORG, NS)
        return {
            uri: documents_repo.DocumentHead(
                row["version"], row["content_sha256"], row["user_id"], row["revision"]
            )
            for uri, row in self.rows.items()
            if uri in uris and row["superseded_at"] is None
        }


@pytest.fixture
def library(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Library:
    held = _Library()
    monkeypatch.setattr(document_reads, "document_heads", held.heads)
    monkeypatch.setattr(app.drafts, "open_rows_for", held.open_rows_for)
    held.write()
    return held


@pytest.fixture
def as_ana() -> Iterator[None]:
    """Ana is signed in as a person who can write the namespace."""
    with acting_as(
        principal("writer", org=ORG, namespaces=(NS,), subject=ANA, service_account=False)
    ):
        yield


async def _assign(uri: str = URI, **fields: Any) -> StewardshipAssignOutput:
    fields = {"steward": ANA, "review_every_days": 90, **fields}
    return await app.handle_stewardship_assign(
        StewardshipAssignInput(
            org=ORG, namespace=NS, target_kind="document", target_key=uri, **fields
        )
    )


async def _review(sha: str, result: str = "confirmed", uri: str = URI) -> StewardshipItem:
    out = await app.handle_stewardship_review(
        StewardshipReviewInput(
            org=ORG,
            namespace=NS,
            target_kind="document",
            target_key=uri,
            result=result,
            if_match_sha256=sha,
        )
    )
    return out.item


async def _get(uri: str = URI) -> StewardshipGetOutput:
    return await app.handle_stewardship_get(
        StewardshipGetInput(org=ORG, namespace=NS, target_kind="document", target_key=uri)
    )


async def _listed() -> list[StewardshipItem]:
    out = await app.handle_stewardship_list(StewardshipListInput(org=ORG, namespace=NS))
    return out.items


@pytest.mark.usefixtures("as_ana")
async def test_a_resync_of_identical_bytes_keeps_the_review(
    world: _World, library: _Library
) -> None:
    """A source's sync writes the document again with the title and text it had: the
    row is a new version with the stored hash it had, so the confirmed review stays the
    review of the live content. A hash over the row version or the write time would
    read every synced document `out_of_date` after each sync."""
    await _assign()
    sha = library.rows[URI]["content_sha256"]
    reviewed = await _review(sha)
    assert reviewed.state == "current" and reviewed.target_kind == "document"
    assert reviewed.last_review is not None and reviewed.last_review.target_version == 1

    assert library.write(tags=["synced"], revision=2) == sha
    assert library.rows[URI]["version"] == 2
    read = await _get()
    assert read.item is not None and read.item.state == "current"
    assert [r.of_current_content for r in read.reviews] == [True]
    (item,) = await _listed()
    assert (item.target_kind, item.target_key, item.agent) == ("document", URI, "-")
    assert item.state == "current" and item.next_review_at is not None


@pytest.mark.usefixtures("as_ana")
async def test_a_whitespace_only_edit_keeps_the_review(world: _World, library: _Library) -> None:
    """The stored hash covers the title and the text after spacing and line breaks are
    collapsed: an edit to those alone keeps the review, and one changed word in the
    text or in the title outdates it."""
    await _assign()
    sha = library.rows[URI]["content_sha256"]
    await _review(sha)

    respaced = "  A refund is  paid within 30 days.\r\n\r\n\tA manager approves one over 500.\n"
    assert library.write(content=respaced, title=f" {TITLE} ") == sha
    assert (await _get()).item.state == "current"  # type: ignore[union-attr]

    reworded = library.write(content=TEXT.replace("30 days", "14 days"))
    assert reworded != sha
    read = await _get()
    assert read.item is not None and read.item.state == "out_of_date"
    assert [r.of_current_content for r in read.reviews] == [False]
    assert library.write(title="Refund policy") not in (sha, reworded)

    # The older hash is refused with the live one, and nothing is recorded.
    with pytest.raises(PreconditionFailedError) as refused:
        await _review(sha)
    assert refused.value.extra == {"current_sha256": library.rows[URI]["content_sha256"]}
    assert [r["event"] for r in world.rows] == ["assign", "review"]


@pytest.mark.usefixtures("as_ana")
async def test_a_users_document_is_refused(world: _World, library: _Library) -> None:
    """Only a document the namespace owns is a target. One user's answers as a document
    that does not exist, in the same words, and writes nothing; a target a user's write
    replaced reads `missing` and takes no review."""
    library.write("notes/mine.md", user_id="u-7")
    with pytest.raises(NotFoundError) as owned:
        await _assign("notes/mine.md")
    with pytest.raises(NotFoundError) as absent:
        await _assign("notes/absent.md")
    assert owned.value.message == "no live document notes/mine.md in team"
    assert absent.value.message == "no live document notes/absent.md in team"
    assert world.rows == []

    await _assign()
    sha = library.write(user_id="u-7")
    (item,) = await _listed()
    assert item.state == "missing" and item.next_review_at is None
    with pytest.raises(ValidationError, match=f"{URI} is unavailable for review"):
        await _review(sha)
    assert [r["event"] for r in world.rows] == ["assign"]


@pytest.mark.usefixtures("as_ana")
async def test_an_empty_stored_hash_takes_no_review(world: _World, library: _Library) -> None:
    """A row stored without a hash has nothing a review can bind: it takes no steward,
    and an item whose row lost its hash reads `missing` and refuses a review, whatever
    hash the call sends."""
    library.blank_hash()
    with pytest.raises(ValidationError) as refused:
        await _assign()
    assert refused.value.message == (
        "a document stored without a content hash takes no steward; write it again"
    )
    assert world.rows == []

    sha = library.write()
    await _assign()
    library.blank_hash()
    (item,) = await _listed()
    assert item.state == "missing"
    with pytest.raises(ValidationError, match=f"{URI} is unavailable for review"):
        await _review(sha)
    assert [r["event"] for r in world.rows] == ["assign"]


@pytest.mark.usefixtures("as_ana")
async def test_a_review_of_a_document_writes_one_row_and_no_memory(
    world: _World, library: _Library
) -> None:
    """A document has no attestation: each result appends the review row and reads no
    memory. A handler that sent a document through the memory's verify path would find
    no memory under the URI and refuse every review."""
    await _assign()
    sha = library.rows[URI]["content_sha256"]
    for result, state in (
        ("needs_evidence", "needs_evidence"),
        ("correction_requested", "correction_requested"),
        ("confirmed", "current"),
    ):
        assert (await _review(sha, result)).state == state
    assert [r["event"] for r in world.rows] == ["assign", "review", "review", "review"]
    assert {(r["target_kind"], r["target_key"], r["agent"]) for r in world.rows} == {
        ("document", URI, "-")
    }
    assert world.asked == []  # no memory head was read for a document target


async def test_a_memory_and_a_document_of_one_name_are_two_items(
    world: _World, library: _Library
) -> None:
    """A memory key and a document address can be spelled alike: each is its own target
    with its own head, and the ceiling counts both."""
    world.holds(URI)
    await _assign()
    await app.handle_stewardship_assign(
        StewardshipAssignInput(
            org=ORG,
            namespace=NS,
            target_kind="memory",
            target_key=URI,
            steward=ANA,
            review_every_days=60,
        )
    )
    two = [("document", 90), ("memory", 60)]
    assert [(i.target_kind, i.review_every_days) for i in await _listed()] == two
    assert library.read[-1] == [URI] and world.asked[-1] == ("-", "-", "-", URI)
    # The two differ in kind alone, and the list orders them by it: the same answer
    # whichever the store returns first, so a cut at `limit` keeps the same item.
    world.rows.reverse()
    assert [(i.target_kind, i.review_every_days) for i in await _listed()] == two


async def test_an_agent_on_a_document_call_is_not_part_of_its_address(
    world: _World, library: _Library
) -> None:
    """The SDK, the CLI and MCP put the caller's agent on a call that leaves it out: a
    document is one item whatever agent the call carries."""
    await app.handle_stewardship_assign(
        StewardshipAssignInput(
            org=ORG,
            namespace=NS,
            target_kind="document",
            target_key=URI,
            agent="docs",
            steward=ANA,
            review_every_days=90,
        )
    )
    assert [(r["target_key"], r["agent"]) for r in world.rows] == [(URI, "-")]
    assert (await _get()).found
    with pytest.raises(ValidationError, match="a document target names its source_uri"):
        await _assign("")


# ---- the head read -------------------------------------------------------------------

_HEADS_SQL = "content_sha256, user_id"
# `content` or `title` as a column of its own, not inside `content_sha256`.
_TEXT_COLUMN = re.compile(r"(?<![\w.])(content|title|content_preview)(?![\w])")


def _head_row(
    uri: str, version: int, sha: str, user: str = "-", deleted: int = 0, revision: int = 1
) -> dict[str, Any]:
    return {
        "source_uri": uri,
        "version": version,
        "content_sha256": sha,
        "user_id": user,
        "revision": revision,
        "deleted": deleted,
    }


async def test_the_heads_statement_reads_no_content(monkeypatch: pytest.MonkeyPatch) -> None:
    """A list reads the head of up to 500 documents: neither store's statement names the
    title or the text, only the version, the stored hash and the user, bound to the
    caller's org and namespace."""
    ch = RecordingCH().on(_HEADS_SQL, [_head_row(URI, 7, "a" * 64)])
    fetched: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        fetched.append((sql, args))
        return []

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    heads = await documents_repo.document_heads(ORG, NS, [URI], ch=ch)
    assert heads == {URI: documents_repo.DocumentHead(7, "a" * 64, "-", 1)}

    (statement,) = ch.statements(_HEADS_SQL)
    assert not _TEXT_COLUMN.search(statement.sql), statement.sql
    assert "org = {org:String} AND namespace = {ns:String}" in statement.sql
    assert statement.params == {"org": ORG, "ns": NS, "uris": [URI], "n": 1}
    ((sql, args),) = fetched
    # Postgres reads a head's whole row, text included, to answer one key of it, so the
    # statement names the row once, for a head newer than the version ClickHouse holds:
    # no other head's hash is used.
    assert "CASE WHEN h.version > s.version THEN h.row->>'content_sha256' END" in sql
    assert len(re.findall(r"\brow\b", sql)) == 1, sql
    assert args == (ORG, NS, [URI], [7])


async def test_the_heads_read_returns_the_revision_under_both_authorities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The head names the revision its row stores: ClickHouse's column under either
    authority, and the Postgres head's own where that head is the newer one. It fails
    when a statement stops reading the column, or when a head ClickHouse does not hold
    yet answers with the revision ClickHouse holds."""
    from server.memory.domain.stewardship import document_head_of

    sha = "a" * 64
    rows = [_head_row("published", 20, sha, revision=5), _head_row("behind", 10, sha, revision=2)]
    uris = ["published", "behind", "unpublished"]
    monkeypatch.setattr(pg, "enabled", lambda: False)
    alone = RecordingCH().on(_HEADS_SQL, rows)
    heads = await documents_repo.document_heads(ORG, NS, uris, ch=alone)
    assert {uri: head.revision for uri, head in heads.items()} == {"published": 5, "behind": 2}
    assert " revision," in alone.statements(_HEADS_SQL)[0].sql

    sent: list[str] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append(sql)
        return [
            # At ClickHouse's version: its copy answers, the revision with it.
            {**_head_row("published", 20, "", revision=9), "content_sha256": None},
            _head_row("behind", 30, sha, revision=3),
            _head_row("unpublished", 40, sha, revision=1),
        ]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    both = RecordingCH().on(_HEADS_SQL, rows)
    heads = await documents_repo.document_heads(ORG, NS, uris, ch=both)
    assert {uri: (head.version, head.revision) for uri, head in heads.items()} == {
        "published": (20, 5),
        "behind": (30, 3),
        "unpublished": (40, 1),
    }
    (sql,) = sent
    assert "h.revision" in sql
    # The head stewardship derives from it carries the same number.
    assert document_head_of(heads["behind"]).revision == 3


async def test_the_heads_read_takes_the_newer_of_the_two_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the newer of a source's committed head and its
    ClickHouse row answers, so a commit ClickHouse does not hold yet is the head, and a
    deleted one answers nothing on either side. Reading ClickHouse alone would serve
    the older hash and call a fresh review out of date."""
    old, new = "a" * 64, "b" * 64
    ch = RecordingCH().on(
        _HEADS_SQL,
        [
            _head_row("published", 20, old),
            _head_row("behind", 10, old),
            _head_row("deleted-in-ch", 10, old, deleted=1),
        ],
    )

    asked: list[dict[str, int]] = []

    async def head_hashes(org: str, namespace: str, held: dict[str, int]) -> dict[str, Any]:
        asked.append(dict(held))
        return {
            # Not newer than ClickHouse's row: Postgres answers no hash for it.
            "published": pg_documents.HeadHash(20, False, "", "u-1", 9),
            "behind": pg_documents.HeadHash(30, False, new, "-", 2),
            "unpublished": pg_documents.HeadHash(40, False, new, "u-7", 1),
            "deleted-head": pg_documents.HeadHash(50, True, new, "-", 3),
        }

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "head_hashes", head_hashes)
    uris = ["published", "behind", "unpublished", "deleted-head", "deleted-in-ch", "absent"]
    assert await documents_repo.document_heads(ORG, NS, uris, ch=ch) == {
        # At one version ClickHouse's copy answers.
        "published": documents_repo.DocumentHead(20, old, "-", 1),
        "behind": documents_repo.DocumentHead(30, new, "-", 2),
        "unpublished": documents_repo.DocumentHead(40, new, "u-7", 1),
    }
    # Superseded rows are read too: a deleted row's version is what a head is newer than.
    assert "superseded_at IS NULL" not in ch.statements(_HEADS_SQL)[0].sql
    assert asked == [
        {
            "published": 20,
            "behind": 10,
            "unpublished": 0,
            "deleted-head": 0,
            "deleted-in-ch": 10,
            "absent": 0,
        }
    ]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    alone = RecordingCH().on(_HEADS_SQL, [_head_row("published", 20, old)])
    assert await documents_repo.document_heads(ORG, NS, uris, ch=alone) == {
        "published": documents_repo.DocumentHead(20, old, "-", 1)
    }
    assert "AND superseded_at IS NULL" in alone.statements(_HEADS_SQL)[0].sql
    assert await documents_repo.document_heads(ORG, NS, [], ch=alone) == {}


async def test_the_heads_read_returns_a_deleted_head_when_asked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a read that asks for deleted heads drops one, returns it unmarked,
    marks a live head, or keeps the filter on live rows under either authority; or when
    the default read returns a deleted head."""
    sha = "a" * 64
    rows = [_head_row("live", 20, sha), _head_row("deleted-in-ch", 10, sha, deleted=1)]
    uris = ["live", "deleted-in-ch", "deleted-head", "absent"]
    head = documents_repo.DocumentHead

    monkeypatch.setattr(pg, "enabled", lambda: False)
    alone = RecordingCH().on(_HEADS_SQL, rows)
    assert await documents_repo.document_heads(ORG, NS, uris, deleted=True, ch=alone) == {
        "live": head(20, sha, "-", 1, False),
        "deleted-in-ch": head(10, sha, "-", 1, True),
    }
    assert "superseded_at IS NULL" not in alone.statements(_HEADS_SQL)[0].sql

    async def head_hashes(org: str, namespace: str, held: dict[str, int]) -> dict[str, Any]:
        return {"deleted-head": pg_documents.HeadHash(50, True, sha, "-", 4)}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "head_hashes", head_hashes)
    both = RecordingCH().on(_HEADS_SQL, rows)
    assert await documents_repo.document_heads(ORG, NS, uris, deleted=True, ch=both) == {
        "live": head(20, sha, "-", 1, False),
        "deleted-in-ch": head(10, sha, "-", 1, True),
        "deleted-head": head(50, sha, "-", 4, True),
    }
    # The default answers the live heads alone.
    assert await documents_repo.document_heads(ORG, NS, uris, ch=both) == {
        "live": head(20, sha, "-", 1)
    }
    assert head(20, sha, "-", 1) == head(20, sha, "-", 1, False)


async def test_postgres_reads_the_row_only_of_a_head_newer_than_clickhouse(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`head_hashes` is sent the version ClickHouse holds of each source and answers a
    hash only for a newer head, so a list of documents ClickHouse already holds makes
    Postgres read no row."""
    sha = "c" * 64
    sent: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, *args))
        return [
            _head_row("a", 30, sha, deleted=0, revision=6),
            {**_head_row("b", 10, "", "u-7", deleted=1), "content_sha256": None},
        ]

    monkeypatch.setattr(pg, "fetch", fetch)
    heads = await pg_documents.head_hashes(ORG, NS, {"b": 10, "a": 20, "bad\x00key": 0})
    assert heads == {
        "a": pg_documents.HeadHash(30, False, sha, "-", 6),
        "b": pg_documents.HeadHash(10, True, "", "u-7", 1),
    }
    sql, *args = sent[0]
    assert "CASE WHEN h.version > s.version THEN h.row->>'content_sha256' END " in sql
    assert "WHERE h.org = $1 AND h.namespace = $2" in sql
    # A key Postgres cannot store holds no head and is not sent.
    assert args == [ORG, NS, ["a", "b"], [20, 10]]
    assert await pg_documents.head_hashes(ORG, NS, {}) == {} and len(sent) == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_heads_statement_reads_the_live_row_of_each_source(
    tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On the table as the schema makes it: the newest version of a source answers, a
    deleted document and another namespace's answer nothing, and the hash read back is
    the one `knowledge.get` and `knowledge.dedup_list` serve for the row."""
    from server.knowledge.app.document_reads import _get_output
    from server.knowledge.store.chunks import find_doc_duplicate_clusters

    def stored(uri: str, version: int, **fields: Any) -> dict[str, Any]:
        row = documents_repo.build_document_row(
            prior=None,
            org=ORG,
            namespace=NS,
            source_uri=uri,
            title=TITLE,
            content=TEXT,
            version=version,
        )
        return {**row, **fields}

    first, rewritten = stored(URI, 1), stored(URI, 2, user_id="u-7", revision=2)
    gone = stored("gone.md", 3, superseded_at="2026-01-01 00:00:00")
    other = stored("other.md", 4, namespace="elsewhere")
    twin = stored("copy.md", 5)
    db = KeptCH(tmp_path_factory.mktemp("document-heads"), ddl("documents"))
    await db.insert("loom.documents", [first, rewritten, gone, other, twin])
    monkeypatch.setattr(pg, "enabled", lambda: False)
    uris = [URI, "gone.md", "other.md", "copy.md"]
    heads = await documents_repo.document_heads(ORG, NS, uris, ch=db)
    sha = first["content_sha256"]
    assert heads == {
        URI: documents_repo.DocumentHead(2, sha, "u-7", 2),
        "copy.md": documents_repo.DocumentHead(5, sha, "-", 0),
    }
    # Asked for deleted heads too, the deleted document answers, marked.
    assert await documents_repo.document_heads(ORG, NS, uris, deleted=True, ch=db) == {
        **heads,
        "gone.md": documents_repo.DocumentHead(3, sha, "-", 0, True),
    }
    # One document, one value: the get's field and the duplicate cluster's are the column.
    (got,) = [r for r in await documents_repo._read(ORG, NS, ["copy.md"], False, db)]
    assert _get_output(documents_repo._hydrate(got), "copy.md").content_sha256 == sha
    (cluster,) = await find_doc_duplicate_clusters(ORG, NS, ch=db)
    assert cluster["content_sha256"] == sha
