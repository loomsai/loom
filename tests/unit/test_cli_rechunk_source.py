"""`loom rechunk`: the documents a run selects, the ones it leaves as they are, what it
writes, books and estimates, the spend cap that holds it, its rows on Health → Workers,
and what it prints and exits with. Every store is stubbed; the planner and the reuse
count are the real ones, under an embedder with its own tokenizer."""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.cli import ops
from server.cli.app import main
from server.embedding import embedder as served
from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
from server.knowledge.app import discussion_writes, mirrors, vector_reuse, writes
from server.knowledge.domain import access_list
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.chunking import embed_input_digest
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import sources as sources_repo
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from server.llm import customer
from server.observability import budget, cost_accumulator, events
from server.settings import settings
from server.workers import cost_event, status_store
from tests.unit.embedder_tokens import PricedEmbedder, set_windows

ORG, NS = "acme", "docs"
MIRROR = "acl-0123456789abcdef01234567"
PRICE = 0.02  # USD per 1,000 tokens, the stub embedder's
UPLOAD = "upload/a.pdf"
ACCESS = '{"anyone":false,"domains":[],"emails":["ana@example.com"],"groups":[],"owner":"","unread":false}'
SECTION = "Refunds are issued within fourteen days of a return being received at the warehouse. "
# The cap check as the module defines it, before a test stubs it.
REAL_OVER_CAP = budget.namespace_over_cap


def _note(i: int) -> str:
    """A short section: one window under any window setting here."""
    return f"# Note {i}\n\nShort note {i} about returns."


def _notes(n: int) -> str:
    return "\n\n".join(map(_note, range(n)))


def _prose() -> str:
    """Two long sections, which a smaller window cuts otherwise, and two short ones, which
    stay one window each."""
    return "\n\n".join([*(f"# Part {n}\n\n{SECTION * 6}" for n in range(2)), _notes(2)])


def _code() -> str:
    return "\n".join(f"def step_{n}(order):\n    return order.total * {n}\n" for n in range(6))


def _row(uri: str, content: str, n: int, **over: Any) -> DocumentRow:
    return DocumentRow(
        **{
            "org": ORG,
            "namespace": NS,
            "source_uri": uri,
            "doc_id": f"00000000-0000-0000-0000-{n:012d}",
            "content": content,
            "title": f"Doc {n}",
            "tags": ["source:handbook"],
            "metadata": "{}",
            "version": 10 + n,
            "revision": 1,
            "ingested_at": datetime(2026, 1, 1) + timedelta(minutes=n),
            **over,
        }
    )


class _World:
    """The stores a run reads and writes, and what it sent them."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.embedder = PricedEmbedder(limit=64, dim=4)
        self.docs: dict[str, DocumentRow] = {}
        self.source: KnowledgeSource | None = KnowledgeSource(
            org=ORG, namespace=NS, name="handbook", kind="gdrive", source_id="s-1"
        )
        self.mirror = MIRROR
        self.live: dict[str, list[str]] = {}
        self.vectors: dict[str, list[float]] = {}
        self.raises: dict[str, BaseException] = {}
        self.over_cap: list[bool] = []
        self.listings: list[dict[str, Any]] = []
        self.live_reads: list[tuple[str, list[str]]] = []
        self.upserts: list[dict[str, Any]] = []
        self.booked: list[tuple[str, dict[str, Any], float]] = []
        self.cap_reads: list[tuple[str, str, bool]] = []
        self.flushes = 0
        self.rows: list[dict[str, Any]] = []
        monkeypatch.setattr(served, "_cached", self.embedder)
        monkeypatch.setitem(
            cost_accumulator.PRICE_PER_1K_TOKENS, self.embedder.model_name, (PRICE, 0.0)
        )
        monkeypatch.setitem(
            cost_accumulator._EMBEDDING_PRICE_PER_1K_TOKENS, self.embedder.model_name, (PRICE, 0.0)
        )
        monkeypatch.setattr(sources_repo, "get_source", self._get_source)
        monkeypatch.setattr(mirrors, "live_mirror", self._live_mirror)
        monkeypatch.setattr(documents_repo, "live_addresses", self._list)
        monkeypatch.setattr(documents_repo, "get_many_by_uris", self._get_many)
        monkeypatch.setattr(discussion_writes, "carried_maps", self._no_maps)
        monkeypatch.setattr(chunks_repo, "live_inputs", self._live_inputs)
        monkeypatch.setattr(chunks_repo, "vectors_by_input", self._vectors)
        monkeypatch.setattr(writes, "handle_knowledge_upsert", self._upsert)
        monkeypatch.setattr(budget, "namespace_over_cap", self._over_cap)
        monkeypatch.setattr(events, "get_emitter", lambda: self)
        monkeypatch.setattr(cost_event, "emit_worker_cost_event_for", self._emit)
        monkeypatch.setattr(cost_event, "write_private_cost_event_for", self._write_private)
        monkeypatch.setattr(status_store, "record_manual_pass", self._record)

    def add(self, row: DocumentRow, *, stored: bool = False) -> DocumentRow:
        """`row`, with live chunks cut under the windows in force when `stored`."""
        self.docs[row.source_uri] = row
        if stored:
            self.live[row.source_uri] = self.digests(row)
        return row

    def digests(self, row: DocumentRow) -> list[str]:
        """The embedding inputs a rewrite of `row` plans under the windows in force."""
        plan = writes.rewrite_plan(ops._rewrite_body(row), row, None, self.embedder)
        return [embed_input_digest(t) for t in writes.embedding_texts(plan)]

    def store_vectors(self, row: DocumentRow) -> None:
        """Every window `row` cuts now holds a stored vector."""
        self.vectors |= {d: [0.5] * 4 for d in self.digests(row)}

    async def _get_source(self, org: str, ns: str, name: str, **_: Any) -> Any:
        if self.source is None or self.source.name != name:
            return None
        return self.source

    async def _live_mirror(self, org: str, ns: str) -> str:
        return self.mirror

    async def _list(self, org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        self.listings.append({"namespace": namespace, **kw})
        tag = kw.get("tag_filter")
        prefixes = kw.get("uri_prefixes")
        rows = [
            {"source_uri": r.source_uri, "ingested_at": r.ingested_at}
            for r in self.docs.values()
            if r.namespace == namespace
            and (tag is None or set(tag.tags) & set(r.tags))
            and (not prefixes or any(r.source_uri.startswith(p) for p in prefixes))
        ]
        rows.sort(key=lambda r: (r["ingested_at"], r["source_uri"]), reverse=True)
        if (cursor := kw.get("cursor")) is not None:
            rows = [r for r in rows if (r["ingested_at"], namespace, r["source_uri"]) < cursor]
        return rows[: kw["limit"]]

    async def _get_many(self, org: str, ns: str, uris: list[str], **_: Any) -> list[DocumentRow]:
        return [self.docs[u] for u in uris if u in self.docs and self.docs[u].namespace == ns]

    async def _no_maps(self, pairs: Any) -> dict[str, Any]:
        return {}

    async def _live_inputs(
        self, org: str, ns: str, model: str, dim: int, uris: list[str], **_: Any
    ) -> dict[str, list[str]]:
        self.live_reads.append((ns, list(uris)))
        assert (model, dim) == (self.embedder.model_name, self.embedder.dim)
        return {u: self.live[u] for u in uris if u in self.live}

    async def _vectors(self, org: str, ns: str, model: str, dim: int, shas: list[str], **_: Any):
        return {d: self.vectors[d] for d in shas if d in self.vectors}

    async def _upsert(self, body: KnowledgeUpsertInput, **kw: Any) -> None:
        """Embeds the body's windows as the write path does, through the reuse lookup."""
        assert kw["rewrite"]  # a stored text, screened under its source's policy
        self.upserts.append({"body": body, **kw, "customer": customer.attribution().namespace})
        head = self.docs[body.source_uri]
        plan = writes.rewrite_plan(body, head, kw["turn_map"], self.embedder)
        await vector_reuse.embed_reusing(
            body.org,
            body.namespace,
            self.embedder,
            writes.embedding_texts(plan),
            source_uris=[body.source_uri],
            copies_of=[body.source_uri],
            path=kw["embed_path"],
        )
        if (error := self.raises.get(body.source_uri)) is not None:
            raise error

    async def _over_cap(self, org: str, ns: str, *, fail_open: bool = True, **_: Any) -> bool:
        self.cap_reads.append((org, ns, fail_open))
        return self.over_cap.pop(0) if self.over_cap else False

    async def flush_now(self) -> None:
        self.flushes += 1

    def _drained(self, kind: str, kw: dict[str, Any]) -> None:
        acc = cost_accumulator.current()
        assert acc is not None, "the spend is booked inside the document's own accumulator"
        snap = acc.drain()
        if cost_event.spent(snap):
            self.booked.append((kind, kw, snap.cost_usd))

    def _emit(self, **kw: Any) -> None:
        self._drained("shared", kw)

    async def _write_private(self, **kw: Any) -> None:
        self._drained("private", kw)

    async def _record(self, worker: str, **kw: Any) -> None:
        self.rows.append({"worker": worker, **kw})


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    set_windows(monkeypatch, 48)
    return _World(monkeypatch)


def _run(**kw: Any) -> ops.RechunkCounts:
    return asyncio.run(ops.rechunk_documents(ORG, NS, **kw))


def _args(**over: Any) -> argparse.Namespace:
    base = {"org": ORG, "namespace": NS, "source": "", "source_uri": "", "dry_run": False}
    return argparse.Namespace(**{**base, "json": False, **over})


def _command(monkeypatch: pytest.MonkeyPatch, **over: Any) -> int:
    monkeypatch.setattr(ops, "run_connected", lambda run, **_: asyncio.run(run(None)))
    return ops._cmd_rechunk(_args(**over))


def _pages_of(monkeypatch: pytest.MonkeyPatch, size: int) -> None:
    """The command's runs read pages of `size` documents."""
    real = ops.rechunk_documents

    async def paged(*a: Any, **kw: Any) -> ops.RechunkCounts:
        return await real(*a, **{**kw, "page_size": size})

    monkeypatch.setattr(ops, "rechunk_documents", paged)


def test_source_and_source_uri_together_exit_2(capsys: pytest.CaptureFixture[str]) -> None:
    argv = ["rechunk", "--org", ORG, "--namespace", NS, "--source", "a", "--source-uri", "u"]
    with pytest.raises(SystemExit) as refused:
        main(argv)
    assert refused.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err


def test_an_unknown_source_exits_2_and_reads_no_document(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.source = None
    assert _command(monkeypatch, source="Handbook") == ops.EXIT_REFUSED
    assert capsys.readouterr().err == f"error: no active source named handbook in {ORG}/{NS}\n"
    assert world.listings == [] and world.rows == []


def test_an_assigned_source_selects_by_its_prefix_and_a_namespace_source_by_its_tag(
    world: _World,
) -> None:
    # The run names the source as it was looked up.
    assert _run(source=" Handbook ").source == "handbook"
    world.source = dataclasses.replace(
        world.source, credential_mode="worker", worker_subject="bot-1", source_id="s-9"
    )
    _run(source="handbook")
    by_tag, by_prefix = world.listings
    assert (by_tag["namespace"], by_tag["tag_filter"].tags, by_tag["tag_filter"].match) == (
        NS,
        ("source:handbook",),
        "exact_any",
    )
    assert "uri_prefixes" not in by_tag
    assert by_prefix["namespace"] == NS and "tag_filter" not in by_prefix
    assert by_prefix["uri_prefixes"] == [assigned_prefix("s-9")]


def test_a_mirrored_source_reads_writes_and_books_in_its_mirror(world: _World) -> None:
    world.source = dataclasses.replace(world.source, access="mirrored", source_id="s-2")
    row = world.add(
        _row(
            "gdrive:f1#s-2",
            _prose(),
            1,
            namespace=MIRROR,
            tags=["source-id:s-2"],
            access_json=ACCESS,
        )
    )
    counts = _run(source="handbook", dry_run=False)
    assert (counts.home, counts.rewritten, counts.failed) == (MIRROR, 1, [])
    assert world.listings[0]["namespace"] == MIRROR
    assert world.listings[0]["tag_filter"].tags == ("source-id:s-2",)
    assert world.live_reads == [(MIRROR, [row.source_uri])]
    (upsert,) = world.upserts
    assert (upsert["body"].namespace, upsert["customer"]) == (MIRROR, MIRROR)
    # The stored list goes back as it was read, byte for byte.
    assert access_list.to_json(upsert["permissions"]) == ACCESS
    assert world.cap_reads[0] == (ORG, MIRROR, False)
    assert [(kind, kw["namespace"]) for kind, kw, _ in world.booked] == [("private", MIRROR)]


def test_a_mirrored_source_with_no_mirror_reads_nothing(world: _World) -> None:
    world.source = dataclasses.replace(world.source, access="mirrored")
    world.mirror = ""
    counts = _run(source="handbook", dry_run=False)
    assert (counts.home, counts.documents) == (NS, 0)
    assert world.listings == [] and world.upserts == []


def test_an_unchanged_document_is_neither_embedded_nor_written(world: _World) -> None:
    world.add(_row("notes/a.md", _prose(), 1), stored=True)
    counts = _run(source="handbook", dry_run=False)
    assert (counts.documents, counts.unchanged, counts.classes) == (1, 1, {})
    assert world.upserts == [] and world.embedder.calls == [] and world.booked == []


def test_a_changed_class_counts_its_new_windows_reused_windows_and_cost(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    prose = world.add(_row("notes/a.md", _prose(), 1), stored=True)
    code = world.add(_row("src/app.py", _code(), 2), stored=True)
    world.store_vectors(prose)
    world.store_vectors(code)
    set_windows(monkeypatch, 40)
    monkeypatch.setattr(settings, "knowledge_window_tokens_code", 48)
    counts = _run(source="handbook", dry_run=False)
    assert (counts.documents, counts.unchanged, counts.rewritten) == (2, 1, 1)
    (changed,) = counts.classes.items()
    name, c = changed
    assert name == "prose" and c.documents == 1
    sent = [t for call in world.embedder.calls for t in call]
    assert c.re_embedded == len(sent) > 0 and c.reused > 0
    assert c.windows == c.re_embedded + c.reused
    tokens = sum(map(world.embedder.count_tokens, sent))
    assert c.cost_usd == pytest.approx(tokens / 1000 * PRICE)
    (upsert,) = world.upserts
    assert upsert["review_route"] == "internal:rechunk" and upsert["embed_path"] == "rechunk"
    assert upsert["read_version"] == prose.version
    [(kind, kw, booked)] = world.booked
    assert (kind, kw["namespace"], kw["operation"]) == ("shared", NS, "cli.rechunk")
    assert booked == pytest.approx(c.cost_usd)
    assert counts.duration_s > 0 and counts.priced


def test_dry_run_estimates(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """A document of ten planned windows, six of them among its live inputs: four are
    re-embedded and six reused, at the price of the four's tokens, with no embedding
    call and nothing written or recorded."""
    row = world.add(_row("notes/a.md", _notes(10), 1))
    plan = writes.rewrite_plan(ops._rewrite_body(row), row, None, world.embedder)
    assert len(plan) == 10
    digests = [embed_input_digest(t) for t in writes.embedding_texts(plan)]
    world.live[row.source_uri] = digests[:6]
    counts = _run(dry_run=True)
    c = counts.classes["prose"]
    assert (c.windows, c.re_embedded, c.reused, c.cost_estimated) == (10, 4, 6, True)
    tokens = sum(chunk.tokens for chunk in plan[6:])
    assert c.cost_usd == pytest.approx(
        cost_accumulator.embed_cost_usd(world.embedder.model_name, tokens)
    )
    assert world.embedder.calls == [] and world.upserts == []
    assert world.cap_reads == [] and world.booked == [] and world.rows == []


def test_a_failed_cap_read_holds_the_run_before_any_write(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The cap is read with fail_open=False: a spend read that raises counts as over it."""
    monkeypatch.setattr(budget, "namespace_over_cap", REAL_OVER_CAP)

    async def unreadable(*_: Any, **__: Any) -> bool:
        raise ConnectionError("the ledger is unreachable")

    monkeypatch.setattr(budget, "operation_over_share", unreadable)
    world.add(_row("notes/a.md", _prose(), 1))
    assert _command(monkeypatch, source="handbook") == ops.EXIT_HELD
    assert world.listings == [] and world.upserts == []
    assert "held at the daily spend cap of acme/docs after 0 document(s)" in capsys.readouterr().out


def test_a_page_that_spent_past_the_cap_holds_the_run_and_later_pages_are_not_read(
    world: _World,
) -> None:
    for n in range(3):
        world.add(_row(f"notes/{n}.md", _prose(), n))
    world.over_cap = [False, True]
    counts = asyncio.run(ops.rechunk_documents(ORG, NS, dry_run=False, page_size=2))
    assert counts.held_at_cap and counts.exit_code() == ops.EXIT_HELD
    # The next page is listed, and none of it is read or written.
    assert len(world.listings) == 2 and len(world.upserts) == 2 and counts.documents == 2
    # The spend is in the ledger before the cap is read again.
    assert world.flushes >= 2


def test_a_last_page_that_spent_past_the_cap_finishes_the_run(world: _World) -> None:
    for n in range(2):
        world.add(_row(f"notes/{n}.md", _prose(), n))
    world.over_cap = [False, True]
    counts = asyncio.run(ops.rechunk_documents(ORG, NS, dry_run=False, page_size=2))
    assert (counts.held_at_cap, counts.exit_code(), counts.rewritten) == (False, 0, 2)
    assert len(world.cap_reads) == 1


def test_dry_run_writes_no_pass_row(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.add(_row("notes/a.md", _prose(), 1))
    assert _command(monkeypatch, dry_run=True) == 0
    assert world.rows == [] and world.upserts == []


def test_progress_rows_share_the_pass_and_the_final_row_is_partial_when_held(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    for n in range(3):
        world.add(_row(f"notes/{n}.md", _prose(), n))
    world.over_cap = [False, True]
    monkeypatch.setattr(ops, "PROGRESS_EVERY_S", 0.0)
    _pages_of(monkeypatch, 2)
    assert _command(monkeypatch) == ops.EXIT_HELD
    *progress, final = world.rows
    assert progress and all(r["status"] == "partial" for r in progress)
    assert {(r["worker"], r["pass_id"], r["started"]) for r in world.rows} == {
        (ops.RECHUNK_WORKER, final["pass_id"], final["started"])
    }
    assert final["status"] == "partial" and final["namespace"] == NS
    assert json.loads(final["detail"])["state"] == "held at the spend cap"
    assert final["items_planned"] == 2 and final["items_done"] == 2


def test_a_mirrors_run_writes_its_end_row_alone_with_its_state_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every row of a mirror's run carries its start as its finish, so a progress row could
    not be told from the end: the run writes none."""
    world.source = dataclasses.replace(world.source, access="mirrored", source_id="s-2")
    for n in range(2):
        world.add(_row(f"gdrive:f{n}#s-2", _prose(), n, namespace=MIRROR, tags=["source-id:s-2"]))
    monkeypatch.setattr(ops, "PROGRESS_EVERY_S", 0.0)
    assert _command(monkeypatch, source="handbook") == 0
    assert len(world.upserts) == 2
    (row,) = world.rows
    assert (row["namespace"], row["status"]) == (NS, "ok")
    assert row["finished"] == row["started"]
    assert "items_planned" not in row and "spent_usd" not in row
    assert json.loads(row["detail"]) == {"command": "loom rechunk", "state": "done"}


@pytest.mark.parametrize(
    ("error", "status"),
    [(ConnectionError("the store is unreachable"), "failed"), (KeyboardInterrupt(), "cancelled")],
)
def test_a_run_that_raises_ends_its_row_with_its_counts_and_spend_as_they_stood(
    world: _World, monkeypatch: pytest.MonkeyPatch, error: BaseException, status: str
) -> None:
    """The run raises before its first timed progress row: its end still counts the
    documents it wrote and what they spent."""
    for n in range(3):
        world.add(_row(f"notes/{n}.md", _prose(), n))
    _pages_of(monkeypatch, 2)

    async def second_page_raises(org: str, namespace: str, **kw: Any) -> Any:
        if world.listings:
            raise error
        return await world._list(org, namespace, **kw)

    monkeypatch.setattr(documents_repo, "live_addresses", second_page_raises)
    with pytest.raises(type(error)):
        _command(monkeypatch)
    started, final = world.rows
    # The row the run wrote as it started, replaced by its end.
    assert (started["status"], started["items_planned"], started["spent_usd"]) == ("partial", 0, 0)
    assert (started["pass_id"], started["started"]) == (final["pass_id"], final["started"])
    assert final["status"] == status
    assert json.loads(final["detail"])["state"] == f"stopped: {type(error).__name__}"
    assert (final["items_planned"], final["items_done"]) == (2, 2)
    spent = sum(booked for *_, booked in world.booked)
    assert spent > 0 and final["spent_usd"] == pytest.approx(spent)


def test_a_run_that_raises_before_it_starts_ends_with_its_state_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def unreadable(*_: Any, **__: Any) -> Any:
        raise ConnectionError("the store is unreachable")

    monkeypatch.setattr(sources_repo, "get_source", unreadable)
    with pytest.raises(ConnectionError):
        _command(monkeypatch, source="handbook")
    (row,) = world.rows
    assert (row["namespace"], row["status"], row["finished"]) == (NS, "failed", row["started"])
    assert "items_planned" not in row
    assert json.loads(row["detail"]) == {
        "command": "loom rechunk",
        "state": "stopped: ConnectionError",
    }


def test_a_write_refused_for_a_moved_head_is_failed_and_the_run_goes_on(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for n in range(2):
        world.add(_row(f"notes/{n}.md", _prose(), n))
    world.add(_row(UPLOAD, _prose(), 2, artifact_sha256="ab" * 32))
    world.raises["notes/1.md"] = HeadMoved("notes/1.md")
    assert _command(monkeypatch) == 1
    assert len(world.upserts) == 2
    out = capsys.readouterr().out
    assert "  failed: notes/1.md: HeadMoved: 'notes/1.md' was written by another request" in out
    *_, row = world.rows
    assert (row["status"], row["partial_failures"]) == ("failed", 1)
    # The skipped upload is done; the refused document's windows are not written.
    assert (row["items_planned"], row["items_done"]) == (3, 2)
    assert row["rows_written"] == len(world.digests(world.docs["notes/0.md"]))


def test_a_listed_address_with_no_live_row_is_a_failed_document(world: _World) -> None:
    counts = _run(source_uri="notes/gone.md", dry_run=False)
    assert (counts.documents, counts.failed) == (1, ["notes/gone.md: no live document row"])
    assert counts.exit_code() == 1 and world.live_reads == []


def test_an_uploaded_file_is_skipped_and_named(world: _World) -> None:
    world.add(_row(UPLOAD, _prose(), 1, artifact_sha256="ab" * 32))
    world.add(_row("notes/b.md", _prose(), 2, metadata='{"ingested_format": "pdf"}'))
    counts = _run(dry_run=False)
    assert (counts.documents, counts.skipped_uploads, counts.rewritten) == (2, [UPLOAD], 1)
    assert [u["body"].source_uri for u in world.upserts] == ["notes/b.md"]
    assert world.live_reads == [(NS, ["notes/b.md"])]


def test_json_prints_one_object_that_reads_back_to_the_counts(
    world: _World, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world.add(_row("notes/a.md", _prose(), 1))
    world.add(_row("notes/b.md", _prose(), 2), stored=True)
    world.add(_row(UPLOAD, _prose(), 3, artifact_sha256="ab" * 32))
    rc = _command(monkeypatch, json=True)
    printed = json.loads(capsys.readouterr().out)
    classes = {k: ops.ClassCounts(**v) for k, v in printed.pop("classes").items()}
    counts = ops.RechunkCounts(**printed, classes=classes)
    assert rc == counts.exit_code() == 0
    assert (counts.documents, counts.unchanged, counts.rewritten) == (3, 1, 1)
    assert counts.skipped_uploads == [UPLOAD]
    assert counts.classes["prose"].re_embedded > 0


def test_the_printed_table_of_fixed_counts() -> None:
    counts = ops.RechunkCounts(
        ORG,
        NS,
        NS,
        source="s",
        documents=42,
        unchanged=3,
        skipped_uploads=[UPLOAD],
        rewritten=37,
        failed=["notes/x.md: HeadMoved: moved"],
        classes={
            "prose": ops.ClassCounts(30, 410, 122, 288, 0.0031),
            "code": ops.ClassCounts(8, 96, 0, 96, 0.0),
        },
        duration_s=41.24,
        dry_run=False,
        model="token-test-embedder",
    )
    assert ops.rechunk_lines(counts) == [
        "re-chunked source s of acme/docs: 42 document(s), 3 unchanged, "
        "1 uploaded file(s) skipped, 1 failed",
        "class        documents  windows  re-embedded  reused  cost_usd",
        "prose               30      410          122     288    0.0031",
        "code                 8       96            0      96    0.0000",
        "total               38      506          122     384    0.0031",
        "took 41.2 s; model token-test-embedder",
        "an uploaded file is cut from its original, not its stored text: ingest the original "
        "again to re-chunk it",
        f"  to ingest again: {UPLOAD}",
        "  failed: notes/x.md: HeadMoved: moved",
    ]
    held = dataclasses.replace(
        counts, home=MIRROR, failed=[], skipped_uploads=[], held_at_cap=True, priced=False
    )
    assert ops.rechunk_lines(held)[0].startswith(
        f"re-chunked source s of acme/docs (documents in acme/{MIRROR}): "
    )
    assert ops.rechunk_lines(held)[-2:] == [
        "took 41.2 s; model token-test-embedder (the model has no price: cost shows 0)",
        f"held at the daily spend cap of acme/{MIRROR} after 42 document(s); run the command "
        "again after the cap resets",
    ]
    estimate = dataclasses.replace(counts, dry_run=True, failed=[], skipped_uploads=[])
    assert ops.rechunk_lines(estimate)[0].startswith("would re-chunk source s of acme/docs: ")
    assert ops.rechunk_lines(estimate)[-1] == (
        "(estimated: at most this many windows re-embedded; run with --apply to re-chunk)"
    )
