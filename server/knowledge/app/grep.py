"""knowledge.grep (FR-69): every line of the readable namespaces' documents that matches a
pattern, in path and line order, a bounded page at a time. Reads the namespaces' own live
documents, leaving out withheld copies and, under the Postgres authority, rows their heads
do not serve. A private source's copies live in mirror namespaces, which no token reads, so
grep never runs the checked mirror leg.

A page reads documents in batches: the keys first (Q-G1), then the batch's sizes and
whether each text satisfies the matcher's condition (Q-G2), then the text of the hits, a
sub-batch at a time (Q-G3), each scanned line by line before the next is fetched. It stops
at `limit + 1` matching lines, or between documents once its bytes or its time are spent;
the cursor names that place.

Lines are numbered and matched in each document's served text (`hidden_text.served`), as
knowledge.get numbers them: the passages the original hid are left out unless a person
asks for them with `include_hidden`. The condition stays over the stored text, so a
document whose only match is hidden yields no line."""

from __future__ import annotations

import asyncio
import json
import re
import time
import weakref
from bisect import bisect_right
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from functools import partial

from server.core import ch_params, pg
from server.core.ch import acquire_slot, own_write_reads
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, TOO_MANY_BYTES_CODE, error_code
from server.core.cursors import decode_bound_key, encode_bound_key, not_issued
from server.core.errors import RateLimitedError
from server.core.slots import LoopSemaphores, loop_semaphore
from server.knowledge.api.models_grep import GrepLine, KnowledgeGrepInput, KnowledgeGrepOutput
from server.knowledge.app import copy_freshness, document_rules, hidden_reads
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.app.readable import readable_namespaces
from server.knowledge.domain import grep_match
from server.knowledge.domain.grep_match import DocText, Found, GrepMatcher, Scanned
from server.knowledge.domain.hidden_text import ServedPassage
from server.knowledge.domain.list_order import PathBound
from server.knowledge.domain.serving import serves_document
from server.knowledge.store import document_grep, pg_documents
from server.knowledge.store.document_grep import GrepKey, GrepRow
from server.observability.otel import traced

GREP_SCAN_BYTES_MAX = 64 * 1024 * 1024  # not a setting: max_bytes_to_read of one statement
GREP_PAGE_BYTES_MAX = 8 * GREP_SCAN_BYTES_MAX  # not a setting: document text one call reads
GREP_TEXT_BYTES_MAX = 64 * 1024 * 1024  # not a setting: hit text one call scans line by line
GREP_TEXT_FETCH_MAX = 8 * 1024 * 1024  # not a setting: hit text one statement returns (Q-G3)
GREP_SLOTS = 4  # not a setting: grep calls one process runs at once
GREP_ORG_SLOTS = 2  # not a setting: grep calls one org runs at once in one process
GREP_PEAK_FACTOR = 3  # not a setting: measured peak bytes per byte of hit text held
GREP_DEADLINE_S = 2.0  # not a setting: no statement starts later in a call (budget 3,000 ms)
GREP_STATEMENT_S = 1.0  # not a setting: max_execution_time of Q-G2 after a call's first batch
GREP_FIRST_KEYS = 64  # not a setting: documents in a call's first batch (one granule)
GREP_KEYS_MAX = 5_000  # not a setting: documents in one batch
GREP_THREAD_BYTES = 64 * 1024  # not a setting: hit text above which a batch is scanned off the loop
ORG_BUSY = "too many knowledge.grep calls at once for this organization; retry shortly"
_SLOTS: LoopSemaphores = weakref.WeakKeyDictionary()
_ORG_SLOTS: dict[str, int] = {}  # org -> calls in flight; a key is deleted when its count is 0
_LINE_FEED = re.compile("\n")

Position = tuple[str, str, int]  # (namespace, source_uri, line); line 0 = past the document


@dataclass(frozen=True)
class GrepRequest:
    org: str
    namespaces: tuple[str, ...]
    prefixes: tuple[str, ...]
    matcher: GrepMatcher
    context: int
    limit: int
    after: Position | None
    scope: tuple[str, ...]  # the cursor's scope
    include_hidden: bool = False  # a person's opt-in to the hidden passages


@dataclass
class _Page:
    """What one page has found and spent so far."""

    req: GrepRequest
    withheld: Withheld
    started: float
    found: list[Found] = field(default_factory=list)
    scanned: int = 0
    read_bytes: int = 0  # the text of the documents its batches read
    hit_bytes: int = 0  # of that, the text of the hit rows
    statements: int = 0

    def spent(self) -> str:
        """Why the page may start no more batches ('' while it may)."""
        if self.read_bytes >= GREP_PAGE_BYTES_MAX:
            return "bytes"
        if self.hit_bytes >= GREP_TEXT_BYTES_MAX:
            return "text"
        if time.monotonic() - self.started >= GREP_DEADLINE_S:
            return "deadline"
        return ""


async def handle_knowledge_grep(input: KnowledgeGrepInput) -> KnowledgeGrepOutput:
    req = await resolve_grep(input)  # 422 and 403 before any slot is taken
    async with _grep_slot(req.org):
        return await run_grep(req)


@asynccontextmanager
async def _grep_slot(org: str) -> AsyncIterator[None]:
    """One of the org's GREP_ORG_SLOTS (429 RATE_LIMITED past them), then one of the
    running loop's GREP_SLOTS (503 OVERLOADED after `ch_pool_wait_ms`). The org's count is
    checked and taken with no await between, and its key is deleted when it returns to 0."""
    held = _ORG_SLOTS.get(org, 0)
    if held >= GREP_ORG_SLOTS:
        raise RateLimitedError(ORG_BUSY, retry_after_s=2, reason="grep_org_busy")
    _ORG_SLOTS[org] = held + 1
    try:
        slots = loop_semaphore(_SLOTS, GREP_SLOTS)
        await acquire_slot(slots, "knowledge.grep slot", reason="grep_busy")
        try:
            yield
        finally:
            slots.release()
    finally:
        if _ORG_SLOTS[org] > 1:
            _ORG_SLOTS[org] -= 1
        else:
            del _ORG_SLOTS[org]


async def resolve_grep(input: KnowledgeGrepInput) -> GrepRequest:
    """The request's matcher (422 bad_pattern before any read), its readable namespaces
    (403 for the first refused, and for `include_hidden` from anyone but a person over
    HTTP) and its cursor (422 when not issued for this request)."""
    if input.include_hidden:  # before any read
        document_rules.require_person("include_hidden")
    matcher = grep_match.build(input.pattern, input.mode, input.ignore_case)
    namespaces = await readable_namespaces(input.org, input.namespace, input.namespaces)
    prefixes = tuple(sorted({p for p in input.uri_prefix if p}))
    # `context` and `limit` are not in it: a page may change them.
    scope = (
        "knowledge.grep",
        input.org,
        input.mode,
        "i" if input.ignore_case else "c",
        input.pattern,
        json.dumps(prefixes),
        *sorted(namespaces),
        # Only when set, so a cursor issued without it reads back unchanged.
        *(("include_hidden",) if input.include_hidden else ()),
    )
    return GrepRequest(
        org=input.org,
        namespaces=tuple(namespaces),
        prefixes=prefixes,
        matcher=matcher,
        context=input.context,
        limit=input.limit,
        after=_position(input.cursor, scope) if input.cursor else None,
        scope=scope,
        include_hidden=input.include_hidden,
    )


def _cursor(scope: Sequence[str], at: Position) -> str:
    return encode_bound_key(scope, json.dumps(list(at), separators=(",", ":")))


def _position(cursor: str, scope: Sequence[str]) -> Position:
    """The place a grep cursor names, read back only for the request it was issued for."""
    try:
        namespace, source_uri, line = json.loads(decode_bound_key(cursor, scope))
    except (TypeError, ValueError):
        raise not_issued() from None
    if not (
        isinstance(namespace, str)
        and isinstance(source_uri, str)
        and type(line) is int
        and line >= 0
    ):
        raise not_issued()
    return namespace, source_uri, line


async def run_grep(req: GrepRequest) -> KnowledgeGrepOutput:
    """One page: the matching lines from the request's cursor until `limit + 1` are found,
    the documents end, or the page's bytes or time are spent."""
    page = _Page(req, await copy_freshness.withheld(req.org, req.namespaces), time.monotonic())
    with own_write_reads(), traced("knowledge.grep.page") as span:
        stop, stopped_by = await _scan_page(page)
        lines = page.found[: req.limit]
        if span is not None:
            for name, value in (
                ("statements", page.statements),
                ("documents", page.scanned),
                ("read_bytes", page.read_bytes),
                ("hit_bytes", page.hit_bytes),
                ("lines", len(lines)),
                ("stopped_by", stopped_by),
            ):
                span.set_attribute(name, value)
    return KnowledgeGrepOutput(
        lines=[_grep_line(f) for f in lines],
        truncated=stop is not None,
        scanned_documents=page.scanned,
        next_cursor=None if stop is None else _cursor(req.scope, stop),
    )


def _grep_line(f: Found) -> GrepLine:
    return GrepLine(
        namespace=f.namespace,
        source_uri=f.source_uri,
        line=f.line,
        text=f.text,
        context_before=list(f.before),
        context_after=list(f.after),
        hidden=f.hidden,
    )


def _bound(at: Position | None) -> PathBound | None:
    """Where the documents read continue: inside the document a line names (read again,
    its lines up to that one skipped), else past it."""
    return None if at is None else (at[0], at[1], at[2] > 0)


async def _scan_page(page: _Page) -> tuple[Position | None, str]:
    """Batch after batch until the page ends: the place the next page starts (None at the
    end of the documents) and why it stopped. The first batch runs whatever the clock says,
    so every page scans at least one document past its cursor."""
    req = page.req
    bound = _bound(req.after)
    resume = req.after if req.after and req.after[2] > 0 else None
    keys_n, first = GREP_FIRST_KEYS, True
    last_done: Position | None = None  # past the last batch scanned whole; set by the first
    while True:
        if not first and (why := page.spent()):
            return last_done, why
        page.statements += 1
        keys = await document_grep.grep_keys(
            req.org,
            req.namespaces,
            after=bound,
            prefixes=req.prefixes,
            exclude=page.withheld.sql,
            limit=keys_n,
            bytes_max=GREP_PAGE_BYTES_MAX,
        )
        if not keys:
            return None, ""
        batch = await _batch_rows(page, bound, keys, first)
        if batch is None:
            return last_done, "timeout"
        keys, rows = batch
        page.read_bytes += sum(r.text_bytes for r in rows)
        page.hit_bytes += sum(r.text_bytes for r in rows if r.hit)
        result = await _scan_batch(page, rows, resume, first, _bytes_max(keys))
        page.found += result.found
        page.scanned += result.counted
        if result.stopped_by == "room":
            last = page.found[req.limit - 1]
            return (last.namespace, last.source_uri, last.line), "limit"
        if result.stopped_by == "deadline":
            if not result.documents:
                return last_done, "deadline"
            # Rows, not texts: the scan counts every row of the batch, in Q-G2's order.
            stopped = rows[result.documents - 1]
            return (stopped.namespace, stopped.source_uri, 0), "deadline"
        last_done = (keys[-1].namespace, keys[-1].source_uri, 0)
        bound, resume, first = (keys[-1].namespace, keys[-1].source_uri, False), None, False
        keys_n = _next_batch_size(rows, GREP_PAGE_BYTES_MAX - page.read_bytes)


def _bytes_max(batch: Sequence[GrepKey]) -> int | None:
    """The byte ceiling of a batch's statements: none for one document, which must be read
    for the page to move on."""
    return None if len(batch) == 1 else GREP_SCAN_BYTES_MAX


def _next_batch_size(rows: Sequence[GrepRow], read_left: int) -> int:
    """The keys of the next batch: three quarters of a statement's ceiling (or what the
    page has left) at the last batch's average document size."""
    average = sum(r.text_bytes for r in rows) / max(len(rows), 1)
    aim = min(GREP_SCAN_BYTES_MAX * 3 // 4, read_left) / max(average, 1024)
    return max(1, min(int(aim), GREP_KEYS_MAX))


async def _batch_rows(
    page: _Page, bound: PathBound | None, keys: list[GrepKey], first: bool
) -> tuple[list[GrepKey], list[GrepRow]] | None:
    """Q-G2 from `bound` through the batch's last key: the batch read and its rows. A read
    past the byte ceiling shrinks the batch to a quarter (64, 16, 4, then one document,
    which has no ceiling); None when a statement after the page's first ran out of time."""
    req = page.req
    batch = keys
    while True:
        page.statements += 1
        try:
            rows = await document_grep.grep_rows(
                req.org,
                req.namespaces,
                after=bound,
                through=batch[-1],
                prefixes=req.prefixes,
                exclude=page.withheld.sql,
                condition=req.matcher.sql,
                condition_params=req.matcher.params,
                bytes_max=_bytes_max(batch),
                seconds_max=None if first else GREP_STATEMENT_S,
            )
            return batch, rows
        except Exception as e:  # narrowed to two ClickHouse codes, re-raised otherwise
            code = error_code(e)
            if code == TOO_MANY_BYTES_CODE and len(batch) > 1:
                batch = batch[: max(1, len(batch) // 4)]
                continue
            if code == TIMEOUT_EXCEEDED_CODE and not first:
                return None
            raise


async def _scan_batch(
    page: _Page,
    rows: list[GrepRow],
    resume: Position | None,
    first: bool,
    bytes_max: int | None,
) -> Scanned:
    """The batch's matching lines: the hit rows' text fetched a sub-batch at a time, each
    scanned (off the event loop above GREP_THREAD_BYTES) before the next is fetched. After
    the first batch, no text is fetched past the deadline: the batch stops where the scan
    would, before the sub-batch's first hit row."""
    # served: hidden_text.served
    req = page.req
    deadline = None if first else page.started + GREP_DEADLINE_S
    result = Scanned([], 0, 0, "")
    for sub in _sub_batches(rows):
        hits = [GrepKey(r.namespace, r.source_uri) for r in sub if r.hit]
        texts: dict[GrepKey, tuple[int, str]] = {}
        if hits:
            if deadline is not None and time.monotonic() >= deadline:
                passed = next(i for i, r in enumerate(sub) if r.hit)
                return result.merged(Scanned([], passed, passed, "deadline"))
            page.statements += 1
            # Q-G3's dict stays unnamed: `served` may answer a copy, and a name would hold
            # every text of the sub-batch through its scan and the next fetch.
            texts = await served(
                req.org, await document_grep.grep_texts(req.org, hits, bytes_max=bytes_max)
            )
        scan = partial(
            grep_match.scan_rows,
            iter_doc_texts(sub, texts, include_hidden=req.include_hidden),
            req.matcher,
            context=req.context,
            resume=resume,
            room=req.limit + 1 - len(page.found) - len(result.found),
            deadline=deadline,
        )
        hit_bytes = sum(r.text_bytes for r in sub if r.hit)
        part = await asyncio.to_thread(scan) if hit_bytes > GREP_THREAD_BYTES else scan()
        result = result.merged(part)
        if part.stopped_by:
            break
    return result


def _sub_batches(rows: Sequence[GrepRow]) -> Iterator[Sequence[GrepRow]]:
    """`rows` in order, cut so each part's hit rows make one Q-G3: their text sums to at most
    GREP_TEXT_FETCH_MAX bytes and their keys fit one bound parameter (`ch_params`). A hit
    row over either is the only hit row of its part."""
    start = text = width = 0  # bytes of the part's hit text and of its rendered hit keys
    for i, row in enumerate(rows):
        if not row.hit:
            continue
        key = ch_params.rendered_width((row.namespace, row.source_uri))
        if width and (
            text + row.text_bytes > GREP_TEXT_FETCH_MAX or width + key > ch_params.FIELD_BYTES
        ):
            yield rows[start:i]
            start, text, width = i, 0, 0
        text += row.text_bytes
        width += key
    if start < len(rows):
        yield rows[start:]


async def served(org: str, texts: dict[GrepKey, tuple[int, str]]) -> dict[GrepKey, tuple[int, str]]:
    """The texts their sources' heads serve (`serves_document`) by the revision Q-G3 read;
    all of them without the Postgres authority. One Postgres read a sub-batch."""
    if not pg.enabled() or not texts:
        return texts
    heads = await pg_documents.serving(org, list(texts))
    return {k: v for k, v in texts.items() if serves_document(heads.get(k), v[0])}


def iter_doc_texts(
    rows: Sequence[GrepRow], texts: dict[GrepKey, tuple[int, str]], *, include_hidden: bool
) -> Iterator[DocText]:
    """One DocText per Q-G2 row, in order. Each text is taken out of `texts` as it is
    encoded, and no reference to its `str` outlives the encoding, so the scan holds one
    document's bytes and none of its `str`."""
    for row in rows:
        yield _doc_text(
            row,
            texts.pop(GrepKey(row.namespace, row.source_uri), None) if row.hit else None,
            include_hidden,
        )


def _doc_text(row: GrepRow, text: tuple[int, str] | None, include_hidden: bool) -> DocText:
    """The DocText of one Q-G2 row: a hit row with its served text (`hidden_text.served`
    over Q-G2's spans), encoded once, and the lines of the hidden passages it lists; a hit
    row whose text was not served (its head moved on, it was deleted since Q-G2, or Q-G3
    read another revision than the one Q-G2's spans describe) as a row passed over and not
    counted; any other row with no text."""
    if not row.hit:
        return DocText(row.namespace, row.source_uri, b"", hit=False)
    if text is None or text[0] != row.revision:
        return DocText(row.namespace, row.source_uri, b"", hit=False, counted=False)
    if not row.hidden_json:
        return DocText(row.namespace, row.source_uri, text[1].encode(), hit=True)
    s = hidden_reads.served(
        text[1], row.hidden_json, row.hidden_visible, op="knowledge.grep", include=include_hidden
    )
    hidden = _passage_lines(s.text, s.passages)
    return DocText(row.namespace, row.source_uri, s.text.encode(), hit=True, hidden=hidden)


def _passage_lines(
    text: str, passages: Sequence[ServedPassage]
) -> tuple[tuple[int, int, str], ...]:
    """(first line, last line, reason) of each passage of `text`, lines from 1. The line
    starts are found in one pass, however many passages (a hidden sheet lists one a row)."""
    if not passages:
        return ()
    starts = [0, *(m.end() for m in _LINE_FEED.finditer(text))]
    return tuple(
        (bisect_right(starts, p.start), bisect_right(starts, max(p.end - 1, p.start)), p.reason)
        for p in passages
    )
