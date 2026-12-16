"""knowledge.grep's page (`server.knowledge.app.grep`) over a fake store: lines in path and
line order, the cursor at `limit + 1` and between documents, every line exactly once
across pages, the page's byte, text and time bounds, the hit text fetched by key lists
that fit one bound parameter, the batch that shrinks to one unbounded document, the slots,
the cursor's scope, readability, and the Postgres heads."""

from __future__ import annotations

import asyncio
import random
import subprocess
import sys
import weakref
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.core import ch_params, pg
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, TOO_MANY_BYTES_CODE
from server.core.errors import (
    AuthInsufficientError,
    OverloadedError,
    RateLimitedError,
    ValidationError,
)
from server.knowledge.api.models_grep import KnowledgeGrepInput, KnowledgeGrepOutput
from server.knowledge.app import copy_freshness, document_rules, grep
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain import hidden_text
from server.knowledge.domain.doc_lines import split_lines
from server.knowledge.domain.serving import Serving
from server.knowledge.store import document_grep, pg_documents
from server.knowledge.store.document_grep import GrepKey, GrepRow
from server.observability import invocation
from server.settings import settings
from tests.unit.clock_fake import ManualClock

Key = tuple[str, str]


@dataclass
class FakeStore:
    """Documents by (namespace, source_uri) as (revision, text); `hidden` holds a
    document's hidden spans, `hit` decides the condition, `fail` may raise for a Q-G2
    call, `tick` runs on each one."""

    docs: dict[Key, tuple[int, str]] = field(default_factory=dict)
    hidden: dict[Key, str] = field(default_factory=dict)
    hit: Callable[[str], bool] = lambda text: True
    fail: Callable[[dict[str, Any]], BaseException | None] = lambda call: None
    tick: Callable[[], None] = lambda: None
    keys_calls: list[dict[str, Any]] = field(default_factory=list)
    rows_calls: list[dict[str, Any]] = field(default_factory=list)
    texts_calls: list[list[Key]] = field(default_factory=list)

    def _in_scope(self, key: Key, namespaces: Any, after: Any, prefixes: Any) -> bool:
        if key[0] not in namespaces or (prefixes and not key[1].startswith(tuple(prefixes))):
            return False
        return after is None or (key > after[:2] if not after[2] else key >= after[:2])

    async def grep_keys(self, org: str, namespaces: Any, **kw: Any) -> list[GrepKey]:
        self.keys_calls.append(kw)
        keys = [
            GrepKey(*k)
            for k in sorted(self.docs)
            if self._in_scope(k, namespaces, kw["after"], kw["prefixes"])
        ]
        return keys[: kw["limit"]]

    async def grep_rows(self, org: str, namespaces: Any, **kw: Any) -> list[GrepRow]:
        self.tick()
        self.rows_calls.append(kw)
        failure = self.fail(kw)
        if failure is not None:
            raise failure
        through = tuple(kw["through"])
        return [
            GrepRow(*k, rev, len(text.encode()), hit, self.hidden.get(k, "") if hit else "")
            for k, (rev, text) in sorted(self.docs.items())
            for hit in (self.hit(text),)
            if self._in_scope(k, namespaces, kw["after"], kw["prefixes"]) and k <= through
        ]

    async def grep_texts(self, org: str, keys: Any, **_: Any) -> dict[GrepKey, tuple[int, str]]:
        self.texts_calls.append([tuple(k) for k in keys])
        return {GrepKey(*k): self.docs[tuple(k)] for k in keys if tuple(k) in self.docs}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> FakeStore:
    fake = FakeStore()

    async def withheld(org: str, namespaces: Any, **_: Any) -> Withheld:
        return Withheld()

    async def readable(org: str, namespace: str, names: list[str]) -> list[str]:
        return [namespace, *(n for n in names if n != namespace)]

    monkeypatch.setattr(document_grep, "grep_keys", fake.grep_keys)
    monkeypatch.setattr(document_grep, "grep_rows", fake.grep_rows)
    monkeypatch.setattr(document_grep, "grep_texts", fake.grep_texts)
    monkeypatch.setattr(copy_freshness, "withheld", withheld)
    monkeypatch.setattr(grep, "readable_namespaces", readable)
    return fake


def _input(pattern: str = "hit", **fields: Any) -> KnowledgeGrepInput:
    return KnowledgeGrepInput(org="acme", namespace="team", pattern=pattern, **fields)


async def _grep(pattern: str = "hit", **fields: Any) -> KnowledgeGrepOutput:
    return await grep.handle_knowledge_grep(_input(pattern, **fields))


def _found(out: KnowledgeGrepOutput) -> list[tuple[str, str, int]]:
    return [(g.namespace, g.source_uri, g.line) for g in out.lines]


def _brute_force(store: FakeStore, pattern: str) -> list[tuple[str, str, int]]:
    return [
        (ns, uri, n)
        for (ns, uri), (_, text) in sorted(store.docs.items())
        for n, line in enumerate(split_lines(text), 1)
        if pattern in line
    ]


def _db_error(code: int) -> Exception:
    return RuntimeError(f"Code: {code}. DB::Exception: refused")


async def test_lines_come_in_path_and_line_order(store: FakeStore) -> None:
    store.docs = {
        ("zeta", "a.md"): (1, "hit z\n"),
        ("team", "b.md"): (1, "x\nhit 2\r\nhit 3\n"),
        ("team", "a.md"): (1, "hit 1\n"),
    }
    out = await _grep(namespaces=["zeta"])
    assert _found(out) == [
        ("team", "a.md", 1),
        ("team", "b.md", 2),
        ("team", "b.md", 3),
        ("zeta", "a.md", 1),
    ]
    assert [g.text for g in out.lines] == ["hit 1", "hit 2", "hit 3", "hit z"]
    assert (out.truncated, out.next_cursor, out.scanned_documents) == (False, None, 3)


async def test_limit_plus_one_sets_truncated_and_the_cursor_resumes_after_the_last_line(
    store: FakeStore,
) -> None:
    store.docs = {("team", "a.md"): (1, "hit\nhit\nhit\n"), ("team", "b.md"): (1, "hit\n")}
    first = await _grep(limit=2)
    assert _found(first) == [("team", "a.md", 1), ("team", "a.md", 2)]
    assert first.truncated and first.next_cursor
    asked = len(store.keys_calls)
    rest = await _grep(limit=2, cursor=first.next_cursor)
    assert _found(rest) == [("team", "a.md", 3), ("team", "b.md", 1)]
    assert (rest.truncated, rest.next_cursor) == (False, None)
    # The next page reads the cursor's document again, from its line on.
    assert store.keys_calls[asked]["after"] == ("team", "a.md", True)


@pytest.mark.parametrize("seed", range(3))
async def test_pages_with_cursors_return_every_line_exactly_once(
    store: FakeStore, seed: int
) -> None:
    rng = random.Random(seed)
    for i in range(rng.randint(3, 9)):
        lines = [rng.choice(["hit", "x", "", "a hit b", "y\r"]) for _ in range(rng.randint(0, 9))]
        store.docs[(rng.choice(["team", "zeta"]), f"d{i}.md")] = (1, "\n".join(lines))
    expected = _brute_force(store, "hit")
    for limit in range(1, 8):
        for context in range(4):
            seen: list[tuple[str, str, int]] = []
            cursor = None
            while True:
                page = await _grep(namespaces=["zeta"], limit=limit, context=context, cursor=cursor)
                assert len(page.lines) <= limit
                shown = [
                    (g.source_uri, n)
                    for g in page.lines
                    for n in range(
                        g.line - len(g.context_before), g.line + len(g.context_after) + 1
                    )
                ]
                assert len(shown) == len(set(shown))  # no line twice within an answer
                seen += _found(page)
                if not page.truncated:
                    break
                cursor = page.next_cursor
            assert seen == expected, (limit, context)


async def test_page_bytes_end_the_page_after_the_last_scanned_document(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {("team", f"{i}.md"): (1, "hit\n" + "x" * 2000) for i in range(5)}
    monkeypatch.setattr(grep, "GREP_FIRST_KEYS", 2)
    monkeypatch.setattr(grep, "GREP_PAGE_BYTES_MAX", 3000)
    page = await _grep()
    # The first batch spends the page's bytes: the page stops after its last document.
    assert _found(page) == [("team", "0.md", 1), ("team", "1.md", 1)]
    assert page.truncated and page.scanned_documents == 2
    asked = len(store.keys_calls)
    rest = await _grep(cursor=page.next_cursor)
    assert store.keys_calls[asked]["after"] == ("team", "1.md", False)
    assert _found(rest) == [("team", "2.md", 1), ("team", "3.md", 1)]


async def test_the_hit_text_budget_ends_the_page_after_the_last_scanned_document(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {
        ("team", f"{i}.md"): (1, ("hit\n" if i % 2 else "") + "x" * 100) for i in range(6)
    }
    store.hit = lambda text: "hit" in text
    monkeypatch.setattr(grep, "GREP_FIRST_KEYS", 2)
    monkeypatch.setattr(grep, "GREP_KEYS_MAX", 2)
    monkeypatch.setattr(grep, "GREP_TEXT_BYTES_MAX", 200)
    pages = [await _grep()]
    while pages[-1].truncated:
        pages.append(await _grep(cursor=pages[-1].next_cursor))
    # A page starts batches until its hit text is spent, and every line is found once.
    assert [_found(p) for p in pages] == [
        [("team", "1.md", 1), ("team", "3.md", 1)],
        [("team", "5.md", 1)],
    ]
    assert [p.scanned_documents for p in pages] == [4, 2]


async def test_the_deadline_ends_the_page_but_the_first_batch_always_runs(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {("team", f"{i}.md"): (1, "hit\n") for i in range(4)}
    clock = ManualClock(t=50.0)
    monkeypatch.setattr(grep.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(grep, "GREP_FIRST_KEYS", 2)
    store.tick = lambda: clock.advance(grep.GREP_DEADLINE_S + 1)
    page = await _grep()
    # The first batch ran past the deadline and was scanned whole; no batch started after.
    assert _found(page) == [("team", "0.md", 1), ("team", "1.md", 1)]
    assert page.truncated and len(store.rows_calls) == 1
    assert store.rows_calls[0]["seconds_max"] is None
    rest = await _grep(cursor=page.next_cursor)
    assert _found(rest) == [("team", "2.md", 1), ("team", "3.md", 1)]


async def test_a_deadline_stop_names_the_next_row_of_the_batch(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {("team", f"{i}.md"): (1, "hit\n" if i in (0, 3) else "x\n") for i in range(5)}
    store.hit = lambda text: "hit" in text
    clock = ManualClock(t=50.0)
    # One `time` module: grep and grep_match read this clock.
    monkeypatch.setattr(grep.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(grep, "GREP_FIRST_KEYS", 1)
    # The second batch's statement ends just before the deadline; its scan passes it.
    ticks = iter([0.0, grep.GREP_DEADLINE_S - 0.5])
    store.tick = lambda: clock.advance(next(ticks, 0.0))
    real = grep.grep_match.scan_rows
    scan_ticks = iter([0.0, 1.0])

    def late_scan(rows: Any, *args: Any, **kw: Any) -> Any:
        clock.advance(next(scan_ticks, 0.0))
        return real(rows, *args, **kw)

    monkeypatch.setattr(grep.grep_match, "scan_rows", late_scan)
    page = await _grep()
    # Rows 1-2 are no hits and were passed; the scan stopped before the hit row 3.
    assert _found(page) == [("team", "0.md", 1)]
    assert page.scanned_documents == 3
    assert store.texts_calls == [[("team", "0.md")], [("team", "3.md")]]
    asked = len(store.keys_calls)
    rest = await _grep(cursor=page.next_cursor)
    assert store.keys_calls[asked]["after"] == ("team", "2.md", False)
    assert _found(rest) == [("team", "3.md", 1)]


async def test_no_hit_text_is_read_after_the_deadline(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {("team", f"{i}.md"): (1, "x\n" if i == 1 else "hit\n") for i in range(4)}
    store.hit = lambda text: "hit" in text
    clock = ManualClock(t=50.0)
    monkeypatch.setattr(grep.time, "monotonic", clock.monotonic)
    monkeypatch.setattr(grep, "GREP_FIRST_KEYS", 1)
    # The second batch's statement returns past the deadline.
    ticks = iter([0.0, grep.GREP_DEADLINE_S + 0.5])
    store.tick = lambda: clock.advance(next(ticks, 0.0))
    page = await _grep()
    # Its hit text is never read: the page stops past row 1, before the hit row 2.
    assert store.texts_calls == [[("team", "0.md")]]
    assert _found(page) == [("team", "0.md", 1)] and page.scanned_documents == 2
    asked = len(store.keys_calls)
    rest = await _grep(cursor=page.next_cursor)
    assert store.keys_calls[asked]["after"] == ("team", "1.md", False)
    assert _found(rest) == [("team", "2.md", 1), ("team", "3.md", 1)]


async def test_the_page_span_counts_the_batch_it_stopped_in(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {("team", f"{i}.md"): (1, "hit\n" if i in (0, 2) else "x\n") for i in range(4)}
    store.hit = lambda text: "hit" in text
    attributes: dict[str, Any] = {}
    span = SimpleNamespace(set_attribute=attributes.__setitem__)
    monkeypatch.setattr(grep, "traced", lambda name: nullcontext(span))
    page = await _grep(limit=1)
    # The one batch read every row, and the page stopped in it at the limit.
    assert page.truncated and attributes["stopped_by"] == "limit"
    assert (attributes["read_bytes"], attributes["hit_bytes"]) == (12, 8)


async def test_too_many_bytes_shrinks_the_batch_to_one_unbounded_document(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {("team", f"{i:03}.md"): (1, "hit\n") for i in range(100)}
    store.fail = lambda call: _db_error(TOO_MANY_BYTES_CODE) if call["bytes_max"] else None
    page = await _grep(limit=1000)
    sizes = [(call["through"].source_uri, call["bytes_max"]) for call in store.rows_calls[:4]]
    assert sizes == [
        ("063.md", grep.GREP_SCAN_BYTES_MAX),
        ("015.md", grep.GREP_SCAN_BYTES_MAX),
        ("003.md", grep.GREP_SCAN_BYTES_MAX),
        ("000.md", None),
    ]
    # Every later batch shrinks the same way, and every document is read once.
    assert _found(page) == _brute_force(store, "hit")


async def test_a_statement_timeout_after_the_first_ends_the_page_truncated(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {("team", f"{i}.md"): (1, "hit\n") for i in range(4)}
    monkeypatch.setattr(grep, "GREP_FIRST_KEYS", 2)
    store.fail = lambda call: _db_error(TIMEOUT_EXCEEDED_CODE) if call["seconds_max"] else None
    page = await _grep()
    assert _found(page) == [("team", "0.md", 1), ("team", "1.md", 1)]
    assert page.truncated and store.rows_calls[1]["seconds_max"] == grep.GREP_STATEMENT_S
    # The first batch has no time limit: a timeout there is any other error.
    store.fail = lambda call: _db_error(TIMEOUT_EXCEEDED_CODE)
    with pytest.raises(RuntimeError):
        await _grep()


async def test_scanned_documents_counts_rows_read_up_to_the_stop(store: FakeStore) -> None:
    store.docs = {("team", f"{i}.md"): (1, "hit\n" if i in (1, 3) else "x\n") for i in range(6)}
    store.hit = lambda text: "hit" in text
    page = await _grep(limit=1)
    # The second match, in 3.md, is the limit's extra line: rows 0-3 were read.
    assert (page.scanned_documents, _found(page)) == (4, [("team", "1.md", 1)])
    assert store.texts_calls == [[("team", "1.md"), ("team", "3.md")]]


async def test_a_batch_with_no_hit_row_fetches_no_text(store: FakeStore) -> None:
    store.docs = {("team", f"{i}.md"): (1, "x\n") for i in range(3)}
    store.hit = lambda text: False
    page = await _grep()
    assert (page.lines, page.scanned_documents, page.truncated) == ([], 3, False)
    assert store.texts_calls == []


async def test_the_hit_keys_of_one_text_fetch_fit_one_bound_parameter(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.docs = {("team", f"notes/2025/meeting-{i:04}.md"): (1, "title: x\n") for i in range(4000)}
    monkeypatch.setattr(grep.time, "monotonic", ManualClock(t=50.0).monotonic)
    page = await _grep("absent")
    # Every document is a hit row; the second batch's 3,936 keys take three fetches.
    assert (page.scanned_documents, page.truncated) == (len(store.docs), False)
    assert all(ch_params.fits(keys) for keys in store.texts_calls)
    assert len(store.texts_calls) == 4
    assert sorted(k for keys in store.texts_calls for k in keys) == sorted(store.docs)


@pytest.mark.parametrize(
    "changed",
    [
        {"pattern": "other"},
        {"mode": "regex"},
        {"ignore_case": True},
        {"uri_prefix": ["docs/"]},
        {"namespaces": ["zeta"]},
    ],
)
async def test_a_cursor_of_another_pattern_prefix_or_namespace_set_is_refused(
    store: FakeStore, changed: dict[str, Any]
) -> None:
    store.docs = {("team", "a.md"): (1, "hit\nhit\n")}
    cursor = (await _grep(limit=1)).next_cursor
    assert cursor
    asked = len(store.keys_calls)
    with pytest.raises(ValidationError) as refused:
        await _grep(**{"pattern": "hit", **changed, "cursor": cursor})
    assert refused.value.message == "cursor is not one this op issued for this request"
    assert len(store.keys_calls) == asked
    # Context and limit may change from page to page.
    await _grep(cursor=cursor, context=2, limit=5)


async def test_an_unreadable_name_in_namespaces_is_403_before_any_read(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.app import readable

    async def check(auth: Any, role: Any, *, org: str, namespace: str) -> None:
        if namespace == "other":
            raise PermissionError("no grant on other")

    monkeypatch.setattr(grep, "readable_namespaces", readable.readable_namespaces)
    monkeypatch.setattr(authz, "check_authorized", check)
    with pytest.raises(AuthInsufficientError):
        await _grep(namespaces=["zeta", "other"])
    assert store.keys_calls == []


@pytest.mark.parametrize(
    ("heads", "found"),
    [
        pytest.param({("team", "a.md"): Serving(True, 3, None, None)}, ["b.md"], id="deleted"),
        # Q-G3 read revision 3 and the head has moved on to 4 since Q-G2
        pytest.param({("team", "a.md"): Serving(False, 4, 4, 40)}, ["b.md"], id="moved"),
        pytest.param({("team", "a.md"): Serving(False, 3, 3, 30)}, ["a.md", "b.md"], id="same"),
        pytest.param({}, ["a.md", "b.md"], id="no-heads"),
    ],
)
async def test_rows_their_head_does_not_serve_are_dropped_under_postgres(
    store: FakeStore,
    monkeypatch: pytest.MonkeyPatch,
    heads: dict[Key, Serving],
    found: list[str],
) -> None:
    store.docs = {("team", "a.md"): (3, "hit\n"), ("team", "b.md"): (0, "hit\n")}
    asked: list[list[Key]] = []

    async def serving(org: str, keys: list[Key]) -> dict[Key, Serving]:
        asked.append(list(keys))
        return heads

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_documents, "serving", serving)
    page = await _grep()
    assert [g.source_uri for g in page.lines] == found
    # A dropped row is not counted; one Postgres read for the sub-batch.
    assert page.scanned_documents == len(found)
    assert asked == [[("team", "a.md"), ("team", "b.md")]]


def _hiding(store: FakeStore, *parts: hidden_text.Part, key: Key = ("team", "a.md")) -> None:
    rendered = hidden_text.join_parts(parts)
    store.docs[key] = (1, rendered.content)
    store.hidden[key] = hidden_text.spans_json(rendered.spans, checked=True)


async def test_lines_are_matched_and_numbered_in_the_text_served_without_hidden_passages(
    store: FakeStore,
) -> None:
    """Line 3 is the second visible paragraph, as knowledge.get numbers it; the passage
    the original hid is neither matched nor counted as a line."""
    _hiding(
        store,
        hidden_text.Part("Visible hit one."),
        hidden_text.Part("hit hidden here", reason="low_contrast", place="paragraph 2"),
        hidden_text.Part("Visible hit two."),
    )
    page = await _grep()
    assert [(g.line, g.text, g.hidden) for g in page.lines] == [
        (1, "Visible hit one.", ""),
        (3, "Visible hit two.", ""),
    ]


async def test_a_document_whose_only_match_is_hidden_yields_no_line(store: FakeStore) -> None:
    _hiding(
        store,
        hidden_text.Part("Nothing to see."),
        hidden_text.Part("hit hidden here", reason="vanish", place="paragraph 2"),
    )
    assert (await _grep()).lines == []


async def test_a_hidden_slide_is_matched_and_labelled(store: FakeStore) -> None:
    _hiding(
        store,
        hidden_text.Part("Shown slide."),
        hidden_text.Part("hit on a hidden slide", reason="hidden_slide", place="slide 2"),
    )
    page = await _grep()
    assert [(g.line, g.hidden) for g in page.lines] == [(3, "hidden_slide")]


async def test_each_row_of_a_hidden_sheet_is_labelled_at_its_line(store: FakeStore) -> None:
    """A hidden sheet holds a passage a row: each matching row is labelled, the visible
    lines between them are not."""
    rows = [hidden_text.Part(f"hit row {k}", reason="hidden_sheet", place="sheet 2") for k in "abc"]
    _hiding(store, hidden_text.Part("Visible hit."), *rows, hidden_text.Part("Last hit."))
    page = await _grep()
    assert [(g.line, g.hidden) for g in page.lines] == [
        (1, ""),
        (3, "hidden_sheet"),
        (5, "hidden_sheet"),
        (7, "hidden_sheet"),
        (9, ""),
    ]


async def test_a_person_with_include_hidden_matches_hidden_passages_labelled(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hiding(
        store,
        hidden_text.Part("Visible hit one."),
        hidden_text.Part("hit hidden\nover two lines", reason="low_contrast", place="p 2"),
        hidden_text.Part("Visible hit two."),
    )
    monkeypatch.setattr(document_rules, "review_actor", lambda: "human:ana")
    with invocation.http_call({}, "knowledge.grep"):
        page = await _grep(include_hidden=True)
    assert [(g.line, g.hidden) for g in page.lines] == [
        (1, ""),
        (3, "low_contrast"),
        (6, ""),
    ]


async def test_a_text_of_another_revision_than_its_spans_is_passed_over(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Q-G3 read a newer revision than the one Q-G2's spans describe: the row is not
    served, so no span is applied to text it does not describe."""
    _hiding(
        store,
        hidden_text.Part("Visible hit."),
        hidden_text.Part("hit hidden", reason="low_contrast", place="paragraph 2"),
    )
    fetch = store.grep_texts

    async def newer(org: str, keys: Any, **kw: Any) -> dict[GrepKey, tuple[int, str]]:
        return {k: (rev + 1, text) for k, (rev, text) in (await fetch(org, keys)).items()}

    monkeypatch.setattr(document_grep, "grep_texts", newer)
    page = await _grep()
    assert page.lines == [] and page.scanned_documents == 0


class _Text(str):
    """A fetched text a weak reference can follow."""


@pytest.mark.parametrize("postgres", [False, True])
async def test_no_text_of_a_sub_batch_is_held_into_the_next_fetch(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    store.docs = {("team", f"{i}.md"): (1, f"hit {i}\n") for i in range(3)}
    fetch = store.grep_texts
    fetched: list[weakref.ref[_Text]] = []
    alive: list[int] = []  # the earlier sub-batches' texts still referenced at each fetch

    async def texts(org: str, keys: Any, **kw: Any) -> dict[GrepKey, tuple[int, str]]:
        alive.append(sum(ref() is not None for ref in fetched))
        out = {k: (rev, _Text(text)) for k, (rev, text) in (await fetch(org, keys)).items()}
        fetched.extend(weakref.ref(text) for _, text in out.values())
        return out

    async def serving(org: str, keys: list[Key]) -> dict[Key, Serving]:
        return {}

    monkeypatch.setattr(document_grep, "grep_texts", texts)
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    monkeypatch.setattr(pg_documents, "serving", serving)
    monkeypatch.setattr(grep, "GREP_TEXT_FETCH_MAX", 1)  # one hit row a sub-batch
    page = await _grep()
    assert len(page.lines) == 3
    assert alive == [0, 0, 0]


async def test_large_hit_text_is_scanned_off_the_event_loop(
    store: FakeStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    threaded: list[int] = []
    to_thread = asyncio.to_thread

    async def spy(fn: Callable[[], Any]) -> Any:
        threaded.append(1)
        return await to_thread(fn)

    monkeypatch.setattr(grep.asyncio, "to_thread", spy)
    store.docs = {("team", "small.md"): (1, "hit\n")}
    await _grep()
    assert threaded == []
    store.docs[("team", "large.md")] = (1, "hit\n" + "x" * grep.GREP_THREAD_BYTES)
    page = await _grep()
    assert threaded == [1] and len(page.lines) == 2


def test_slots_answer_503_and_429(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "ch_pool_wait_ms", 20)

    async def run() -> None:
        release, all_held = asyncio.Event(), asyncio.Event()
        held = 0

        async def hold(org: str) -> None:
            nonlocal held
            async with grep._grep_slot(org):
                held += 1
                if held == grep.GREP_SLOTS:
                    all_held.set()
                await release.wait()

        tasks = [asyncio.create_task(hold(org)) for org in ("a", "a", "b", "b")]
        await all_held.wait()
        # The org's third call is refused at once; another org's fifth call waits, then 503.
        with pytest.raises(RateLimitedError) as org_busy:
            async with grep._grep_slot("a"):
                pass
        assert org_busy.value.extra == {"retry_after_s": 2, "reason": "grep_org_busy"}
        with pytest.raises(OverloadedError) as busy:
            async with grep._grep_slot("c"):
                pass
        assert busy.value.extra["reason"] == "grep_busy"
        assert grep._ORG_SLOTS == {"a": 2, "b": 2}
        release.set()
        await asyncio.gather(*tasks)
        assert grep._ORG_SLOTS == {}

    # The slots are the running loop's: a second loop gets its own.
    asyncio.run(run())
    asyncio.run(run())


def test_grep_imports_no_model_provider() -> None:
    code = (
        "import sys, server.knowledge.app.grep\n"
        "loaded = [m for m in sys.modules if m.startswith(('server.llm', 'server.embedding'))]\n"
        "assert not loaded, loaded\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True, timeout=60)
