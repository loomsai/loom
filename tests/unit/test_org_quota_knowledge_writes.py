"""Knowledge writes against an org's documents limit and the chunk cap. A source past
`knowledge_ingest_max_chunks` is refused before anything is embedded or stored, in both
modes. Under the Postgres authority the commit checks the limit (test_org_usage_counts.py),
and a write refuses early, before it embeds or fetches, only an org this process saw at its
limit; a new version of a live source adds none. A source's turn records the files the
limit held back in its state, and a write whose usage counters cannot be read names the
error's kind there. A ClickHouse-only deployment holds no org to a documents limit. The
stores here are the ClickHouse fakes; the Postgres tests run only the early checks as under
that authority."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import asyncpg
import pytest

from server.core import org_quota
from server.core.errors import QuotaExceededError, ValidationError
from server.knowledge.app import ingest_run
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import access_list
from server.knowledge.domain.document_gate import NO_NEW_TEXT
from server.knowledge.store import documents as documents_repo
from server.settings import settings
from tests.unit.document_admission import admitting
from tests.unit.embedder_tokens import set_windows
from tests.unit.test_bulk_add_replace import _entry, _load, _Store
from tests.unit.test_knowledge_source_sync import DOCS, _file, _source

# The real funnel: `_Store` replaces it with its own.
real_insert_many = documents_repo.insert_many
NOW = datetime(2026, 1, 1, tzinfo=UTC).isoformat()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    """The ClickHouse fakes, with a documents limit of 2 by default."""
    org_quota.reset()
    store = _Store(monkeypatch)  # the ClickHouse authority

    async def publish(rows: list[Any], *, retire_older: Any = frozenset(), ch: Any = None) -> None:
        await store.insert_many(rows, admission=NO_NEW_TEXT, over={}, retire_older=retire_older)

    # The real insert, its statement into the in-memory store.
    monkeypatch.setattr(documents_repo, "insert_many", real_insert_many)
    monkeypatch.setattr(documents_repo, "publish", publish)
    monkeypatch.setattr(settings, "org_default_max_documents", 2)
    yield store
    org_quota.reset()


def counted(monkeypatch: pytest.MonkeyPatch, n: int) -> list[str]:
    """The early checks as under the Postgres authority, every org counted at `n` live
    sources; the orgs whose count was read."""
    reads: list[str] = []

    async def read(org: str, unit: str) -> int | None:
        reads.append(org)
        return n

    monkeypatch.setattr(org_quota, "pg", SimpleNamespace(enabled=lambda: True))
    monkeypatch.setattr(org_quota, "counted_usage", read)
    return reads


def test_under_postgres_a_load_past_a_hinted_orgs_limit_is_refused_before_it_is_embedded(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _load(_entry("doc-a"), replace=False)
    reads = counted(monkeypatch, 1)
    org_quota.hold("o", org_quota.DOCUMENTS)  # a commit of this process was refused
    embedded = len(store.embedder.texts)
    with pytest.raises(QuotaExceededError) as e:
        _load(_entry("doc-b"), _entry("doc-c"), replace=False)
    extra = e.value.extra
    assert (extra["unit"], extra["limit"], extra["usage"], extra["adding"]) == (
        "documents",
        2,
        1,
        2,
    )
    assert len(store.embedder.texts) == embedded and store.document_inserts == 1
    # A new version of a live source and one new source fit.
    _load(_entry("doc-a", content="second text"), _entry("doc-b"), replace=False)
    assert store.document_inserts == 3 and reads == ["o", "o"]


def test_clickhouse_only_admits_a_load_past_any_limit_and_reads_none(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ClickHouse-only deployment holds no documents limit: a load of more new sources
    than the default is written whole, and no limit or count is read."""

    def unread(*args: object) -> None:
        raise AssertionError("a limit or a count was read")

    monkeypatch.setattr(org_quota, "limit", unread)
    monkeypatch.setattr(org_quota, "counted_usage", unread)
    out = _load(_entry("doc-a"), _entry("doc-b"), _entry("doc-c"), replace=False)
    assert [w.source_uri for w in out.written] == ["doc-a", "doc-b", "doc-c"]


def test_one_entry_past_the_chunk_cap_refuses_the_load_before_any_is_embedded(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_windows(monkeypatch, 32, 1.0)
    monkeypatch.setattr(settings, "knowledge_ingest_max_chunks", 2)
    with pytest.raises(ValidationError) as e:
        _load(_entry("doc-a"), _entry("doc-b", content="word " * 200), replace=False)
    assert e.value.extra["reason"] == "too_large" and e.value.extra["limit"] == 2
    assert e.value.message.startswith("entries[1] (doc-b) makes ")
    assert store.embedder.texts == [] and store.document_inserts == 0


def _doc(*, deleted: bool) -> documents_repo.DocumentRow:
    return documents_repo.DocumentRow(
        org="o",
        namespace="n",
        source_uri="a",
        doc_id="d",
        content="x",
        version=3,
        superseded_at=datetime(2026, 1, 1) if deleted else None,
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
        revision=1,
    )


@pytest.fixture
def limited(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every org held to a documents limit of 1."""
    org_quota.reset()
    monkeypatch.setattr(settings, "org_default_max_documents", 1)
    yield
    org_quota.reset()


@pytest.mark.usefixtures("limited")
@pytest.mark.asyncio
async def test_under_postgres_an_ingest_of_a_new_source_at_the_limit_ends_before_it_extracts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    async def get_one(org: str, ns: str, uri: str, **kw: Any) -> Any:
        reads.append(uri)
        return _doc(deleted=False) if uri == "a" else None

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    counted(monkeypatch, 1)
    job = {"org": "o", "namespace": "n", "source_uri": "b", "actor": "user:ada", "tags": []}
    await ingest_run._refuse_early(job)  # no hint: the commit checks
    assert reads == ["b"]  # the review's prior read, made for every job
    org_quota.hold("o", org_quota.DOCUMENTS)
    with pytest.raises(ingest_run.JobFailed) as e:
        await ingest_run._refuse_early(job)
    assert e.value.code == "quota_exceeded"
    await ingest_run._refuse_early({**job, "source_uri": "a"})  # a new version fits


@pytest.mark.asyncio
async def test_an_ingest_whose_commit_meets_the_limit_fails_without_a_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def insert_one(*args: Any, **kw: Any) -> None:
        raise QuotaExceededError("documents", 1, 1, 1, NOW)  # as the Postgres commit refuses

    monkeypatch.setattr(documents_repo, "insert_one", insert_one)
    row: Any = {"org": "o", "namespace": "n", "source_uri": "b", "content_sha256": "sha-b"}
    with pytest.raises(ingest_run.JobFailed) as e:
        await ingest_run._insert_document(row, None, admitting(row))
    assert e.value.code == "quota_exceeded"


def _sync_new_files(n: int, turn: sync.TurnResult) -> list[str]:
    """`n` new files through `sync_item`; the ones fetched."""
    src = _source()
    fetched: list[str] = []

    async def fetch_and_write() -> str:
        fetched.append("x")
        return "written"

    for i in range(n):
        f = _file(f"f{i}", DOCS, "r1")
        uri = str(f["webViewLink"])
        assert asyncio.run(
            sync.sync_item(src, f, uri, None, SimpleNamespace(), turn, fetch_and_write)
        )
    return fetched


@pytest.mark.usefixtures("limited")
def test_under_postgres_a_sync_reads_a_hinted_orgs_room_once_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = _source()
    reads = counted(monkeypatch, 1)
    # No hint: nothing read and nothing held back; the commit checks.
    assert not asyncio.run(sync._org_full(src.org, sync.TurnResult(room=5))) and reads == []
    org_quota.hold(src.org, org_quota.DOCUMENTS)  # a commit of this process was refused
    turn = sync.TurnResult(room=5)
    assert _sync_new_files(3, turn) == []
    assert turn.quota_held == 3 and reads == [src.org]
    assert turn.state_error.startswith("quota_exceeded: 3 new files")


@pytest.mark.usefixtures("limited")
def test_a_turn_held_at_the_org_limit_records_quota_exceeded_in_the_sources_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The turn itself ends ok, and the state the source list shows names the files the
    limit held back."""
    counted(monkeypatch, 1)
    org_quota.hold(_source().org, org_quota.DOCUMENTS)
    turn = sync.TurnResult(room=5)
    assert _sync_new_files(2, turn) == []
    detail: dict[str, Any] = {}
    sync._record_turn(detail, turn, NOW)
    assert (detail["status"], detail["changed"]) == ("ok", 0)
    assert detail["error"] == "quota_exceeded: 2 new files past the org's documents limit"


@pytest.mark.usefixtures("limited")
def test_clickhouse_only_a_sync_holds_no_new_file_back(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unread(*args: object) -> None:
        raise AssertionError("a count was read")

    monkeypatch.setattr(org_quota, "counted_usage", unread)
    src = _source()
    org_quota.hold(src.org, org_quota.DOCUMENTS)
    turn = sync.TurnResult(room=5)
    assert not asyncio.run(sync._org_full(src.org, turn)) and turn.org_room is None


def test_a_write_the_org_limit_refuses_after_the_fetch_is_held_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fetch(*args: Any, **_kw: Any) -> Any:
        return sync._Fetched("text", "markdown")

    async def write(*args: Any, **kw: Any) -> Any:
        raise QuotaExceededError("documents", 1, 1, 1, NOW)

    async def current(*args: Any) -> None:
        pass

    monkeypatch.setattr(sync, "_fetch", fetch)
    monkeypatch.setattr(sync, "write_document", write)
    monkeypatch.setattr(sync, "require_current", current)
    turn = sync.TurnResult(kind_state={sync._PICTURES_CHECKED: {}})
    outcome = asyncio.run(
        sync._fetch_and_write(
            _source(),
            "token",  # type: ignore[arg-type]
            _file("f1", DOCS, "r1"),
            "uri",
            turn,
            stored_content_sha256="",
            permissions=access_list.UNREAD,
        )
    )
    assert (outcome, turn.quota_held, turn.waits) == ("skipped", 1, {})
    assert turn.org_room == 0  # the rest of the turn holds new files back unread


def test_a_write_whose_org_counts_cannot_be_read_waits_and_the_state_names_why(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The commit is the check: with the usage counters unreadable it stores nothing, and
    the source's state names the error's kind, never a quota the turn did not meet."""

    async def fetch(*args: Any, **_kw: Any) -> Any:
        return sync._Fetched("text", "markdown")

    async def write(*args: Any, **kw: Any) -> Any:
        raise asyncpg.exceptions.InsufficientPrivilegeError("permission denied")

    async def current(*args: Any) -> None:
        pass

    monkeypatch.setattr(sync, "_fetch", fetch)
    monkeypatch.setattr(sync, "write_document", write)
    monkeypatch.setattr(sync, "require_current", current)
    turn = sync.TurnResult(kind_state={sync._PICTURES_CHECKED: {}})
    outcome = asyncio.run(
        sync._fetch_and_write(
            _source(),
            "token",  # type: ignore[arg-type]
            _file("f1", DOCS, "r1"),
            "uri",
            turn,
            stored_content_sha256="",
            permissions=access_list.UNREAD,
        )
    )
    reason = "write_failed:InsufficientPrivilegeError"
    assert (outcome, turn.waits["f1"][2], turn.quota_held) == ("waiting", reason, 0)
    detail: dict[str, Any] = {}
    sync._record_turn(detail, turn, NOW)
    assert (detail["status"], detail["error"]) == ("failed", "InsufficientPrivilegeError")
