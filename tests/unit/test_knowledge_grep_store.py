"""knowledge.grep's statements, run on clickhouse-local against the real `loom.documents`
table: the next keys in path order, a key range's sizes and hit flags (the live version
decides, deleted and withheld documents are left out), a withheld copy that none of a
page's statements returns and no line of a page holds, the byte ceiling, the text of the
hit keys, and the condition the matcher writes, which folds ASCII only, as `lower` does."""

from __future__ import annotations

import asyncio
import inspect
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from server.core.ch_errors import TOO_MANY_BYTES_CODE, error_code
from server.knowledge.app import copy_freshness, grep
from server.knowledge.app.copy_freshness import Withheld
from server.knowledge.domain import grep_match
from server.knowledge.domain.assigned_source import assigned_prefix
from server.knowledge.domain.list_order import PathBound
from server.knowledge.store import document_grep
from server.knowledge.store.document_grep import GrepKey, GrepRow
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.clock_fake import ManualClock

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

SID = "11111111-1111-4111-8111-111111111111"


def _doc(
    uri: str,
    content: str = "text",
    *,
    ns: str = "team",
    version: int = 1,
    revision: int = 1,
    deleted: bool = False,
) -> str:
    superseded = "toDateTime('2025-02-01 00:00:00', 'UTC')" if deleted else "NULL"
    body = content.replace("\\", "\\\\").replace("'", "\\'")
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version, "
        "revision, superseded_at, ingested_at) VALUES "
        f"('o', '{ns}', '{uri}', '{body}', [], {version}, {revision}, {superseded}, "
        "toDateTime('2025-01-01 00:00:00', 'UTC'))"
    )


def _ch(tmp_path: Path, *inserts: str) -> KeptCH:
    return KeptCH(tmp_path, ddl("documents"), *inserts)


def _no_exclusion(params: dict[str, Any]) -> str:
    return ""


def _keys(ch: KeptCH, *, after: PathBound | None = None, **kw: Any) -> list[tuple[str, str]]:
    kw.setdefault("namespaces", ["team"])
    kw.setdefault("prefixes", [])
    kw.setdefault("exclude", _no_exclusion)
    kw.setdefault("limit", 100)
    found = asyncio.run(
        document_grep.grep_keys("o", kw.pop("namespaces"), after=after, bytes_max=None, ch=ch, **kw)
    )
    return [tuple(k) for k in found]


def _rows(
    ch: KeptCH,
    through: tuple[str, str],
    *,
    pattern: str = "x",
    mode: grep_match.Mode = "literal",
    ignore_case: bool = False,
    after: PathBound | None = None,
    **kw: Any,
) -> list[GrepRow]:
    m = grep_match.build(pattern, mode, ignore_case)
    return asyncio.run(
        document_grep.grep_rows(
            "o",
            kw.pop("namespaces", ["team"]),
            after=after,
            through=GrepKey(*through),
            prefixes=kw.pop("prefixes", []),
            exclude=kw.pop("exclude", _no_exclusion),
            condition=m.sql,
            condition_params=m.params,
            bytes_max=kw.pop("bytes_max", None),
            seconds_max=None,
            ch=ch,
        )
    )


@needs_clickhouse
def test_keys_page_in_path_order_across_namespaces(tmp_path: Path) -> None:
    ch = _ch(
        tmp_path,
        _doc("b.md", ns="zeta"),
        _doc("docs/b.md"),
        _doc("a.md", ns="zeta"),
        _doc("docs/a.md"),
        _doc("other/c.md"),
        _doc("x.md", ns="elsewhere"),
    )
    namespaces = ["zeta", "team"]
    assert _keys(ch, namespaces=namespaces, limit=3) == [
        ("team", "docs/a.md"),
        ("team", "docs/b.md"),
        ("team", "other/c.md"),
    ]
    assert _keys(ch, namespaces=namespaces, after=("team", "other/c.md", False)) == [
        ("zeta", "a.md"),
        ("zeta", "b.md"),
    ]
    assert _keys(ch, namespaces=namespaces, prefixes=["docs/", "b"]) == [
        ("team", "docs/a.md"),
        ("team", "docs/b.md"),
        ("zeta", "b.md"),
    ]


@needs_clickhouse
def test_keys_resume_inclusive_inside_a_document_and_exclusive_after_it(tmp_path: Path) -> None:
    ch = _ch(tmp_path, _doc("a.md"), _doc("b.md"), _doc("c.md"))
    assert _keys(ch, after=("team", "b.md", True)) == [("team", "b.md"), ("team", "c.md")]
    assert _keys(ch, after=("team", "b.md", False)) == [("team", "c.md")]


@needs_clickhouse
def test_rows_return_every_key_in_range_with_sizes_and_hit_flags(tmp_path: Path) -> None:
    ch = _ch(
        tmp_path,
        _doc("a.md", "no match"),
        _doc("b.md", "one Token here", revision=4),
        _doc("c.md", "токен"),
        _doc("d.md", "Token again"),
        _doc("e.md", "Token past the range"),
    )
    rows = _rows(ch, ("team", "d.md"), pattern="Token", after=("team", "a.md", False))
    assert rows == [
        GrepRow("team", "b.md", 4, len(b"one Token here"), True),
        GrepRow("team", "c.md", 1, len("токен".encode()), False),
        GrepRow("team", "d.md", 1, len(b"Token again"), True),
    ]
    texts = asyncio.run(
        document_grep.grep_texts(
            "o", [GrepKey("team", "d.md"), GrepKey("team", "b.md")], bytes_max=None, ch=ch
        )
    )
    assert texts == {
        GrepKey("team", "b.md"): (4, "one Token here"),
        GrepKey("team", "d.md"): (1, "Token again"),
    }


@needs_clickhouse
def test_rows_read_the_live_version_only(tmp_path: Path) -> None:
    ch = _ch(
        tmp_path,
        _doc("a.md", "old needle", version=1),
        _doc("a.md", "new text", version=2, revision=2),
        _doc("b.md", "old text", version=1),
        _doc("b.md", "new needle", version=2, revision=2),
    )
    assert [
        (r.source_uri, r.revision, r.hit) for r in _rows(ch, ("team", "b.md"), pattern="needle")
    ] == [
        ("a.md", 2, False),
        ("b.md", 2, True),
    ]
    texts = asyncio.run(
        document_grep.grep_texts("o", [GrepKey("team", "b.md")], bytes_max=None, ch=ch)
    )
    assert texts == {GrepKey("team", "b.md"): (2, "new needle")}


@needs_clickhouse
def test_rows_leave_out_deleted_and_withheld_documents(tmp_path: Path) -> None:
    copy = assigned_prefix(SID) + "page.md"
    ch = _ch(
        tmp_path,
        _doc("a.md", "needle"),
        _doc("b.md", "needle", version=2, deleted=True),
        _doc(copy, "needle"),
        _doc("z.md", "needle"),
    )
    withheld = Withheld(pairs=frozenset({("team", SID)}))
    assert _keys(ch, exclude=withheld.sql) == [("team", "a.md"), ("team", "z.md")]
    rows = _rows(ch, ("team", "z.md"), pattern="needle", exclude=withheld.sql)
    assert [r.source_uri for r in rows] == ["a.md", "z.md"]
    texts = asyncio.run(
        document_grep.grep_texts(
            "o", [GrepKey("team", "a.md"), GrepKey("team", "b.md")], bytes_max=None, ch=ch
        )
    )
    assert list(texts) == [GrepKey("team", "a.md")]


@needs_clickhouse
@pytest.mark.parametrize(
    "withheld",
    [Withheld(pairs=frozenset({("team", SID)})), Withheld(unread=frozenset({"team"}))],
    ids=["a source past the bound", "stamps unread"],
)
def test_no_statement_returns_the_address_or_text_of_a_withheld_copy(
    tmp_path: Path, withheld: Withheld
) -> None:
    """The module's statements, run as one page runs them: the two over a key range take
    the page's exclusion, and the text is read for the hit keys the second returned. A
    matching copy between two matching documents comes back from none of the three, by
    address or by text, and from all three without the exclusion. A statement that drops
    the term, a text read that answers a key it was not given, and a statement function
    this case does not name each fail here."""
    takes_exclusion = {
        name: "exclude" in inspect.signature(fn).parameters
        for name, fn in vars(document_grep).items()
        if inspect.iscoroutinefunction(fn) and fn.__module__ == document_grep.__name__
    }
    assert takes_exclusion == {"grep_keys": True, "grep_rows": True, "grep_texts": False}
    copy = assigned_prefix(SID) + "page.md"
    ch = _ch(
        tmp_path,
        _doc("a.md", "needle a"),
        _doc(copy, "needle of the copy"),
        _doc("z.md", "needle z"),
    )

    def page(exclude: Callable[[dict[str, Any]], str]) -> tuple[list[str], list[str], Any]:
        keys = _keys(ch, exclude=exclude)
        rows = _rows(ch, keys[-1], pattern="needle", exclude=exclude)
        hits = [GrepKey(r.namespace, r.source_uri) for r in rows if r.hit]
        texts = asyncio.run(document_grep.grep_texts("o", hits, bytes_max=None, ch=ch))
        return (
            [uri for _, uri in keys],
            [r.source_uri for r in rows],
            {key.source_uri: text for key, (_, text) in texts.items()},
        )

    served = {"a.md": "needle a", "z.md": "needle z"}
    assert page(withheld.sql) == (list(served), list(served), served)
    stored = {"a.md": "needle a", copy: "needle of the copy", "z.md": "needle z"}
    assert page(_no_exclusion) == (list(stored), list(stored), stored)


@needs_clickhouse
@pytest.mark.parametrize(
    ("withheld", "found"),
    [
        (Withheld(pairs=frozenset({("team", SID)})), ["a.md", "z.md"]),
        (Withheld(unread=frozenset({"team"})), ["a.md", "z.md"]),
        (Withheld(), ["a.md", assigned_prefix(SID) + "page.md", "z.md"]),
    ],
    ids=["a source past the bound", "stamps unread", "nothing withheld"],
)
def test_a_page_returns_no_line_of_a_withheld_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, withheld: Withheld, found: list[str]
) -> None:
    """`run_grep` over the real statements, a batch of one document and then the rest:
    the page reads what is withheld once and returns the matching lines of the documents
    on each side of a matching copy; its key statements return the copy's address, and
    the page the copy's line, only when nothing is withheld. A batch whose key or size
    statement does not take the page's exclusion fails here."""
    ch = _ch(
        tmp_path,
        _doc("a.md", "needle a"),
        _doc(assigned_prefix(SID) + "page.md", "needle of the copy"),
        _doc("z.md", "needle z"),
    )
    asked: list[tuple[str, ...]] = []

    async def read_withheld(org: str, namespaces: Any, **_: Any) -> Withheld:
        asked.append((org, *namespaces))
        return withheld

    monkeypatch.setattr(document_grep, "_default_client", lambda: ch)
    monkeypatch.setattr(copy_freshness, "withheld", read_withheld)
    monkeypatch.setattr(grep, "GREP_FIRST_KEYS", 1)
    # A statement is a process launch here: on the wall clock a loaded host spends the
    # page's deadline. One `time` module: grep and grep_match read this clock.
    monkeypatch.setattr(grep.time, "monotonic", ManualClock(t=50.0).monotonic)
    read: list[str] = []
    real_keys = document_grep.grep_keys

    async def grep_keys(*args: Any, **kw: Any) -> list[GrepKey]:
        keys = await real_keys(*args, **kw)
        read.extend(key.source_uri for key in keys)
        return keys

    monkeypatch.setattr(document_grep, "grep_keys", grep_keys)
    request = grep.GrepRequest(
        org="o",
        namespaces=("team",),
        prefixes=(),
        matcher=grep_match.build("needle", "literal", False),
        context=0,
        limit=100,
        after=None,
        scope=("knowledge.grep", "o", "team"),
    )
    page = asyncio.run(grep.run_grep(request))
    assert [line.source_uri for line in page.lines] == found
    assert (page.scanned_documents, page.truncated) == (len(found), False)
    # A key the page reads can become its cursor, which carries the address.
    assert read == found
    assert asked == [("o", "team")]


@needs_clickhouse
def test_a_batch_over_the_byte_ceiling_raises_too_many_bytes(tmp_path: Path) -> None:
    ch = _ch(tmp_path, *(_doc(f"{i}.md", "needle " * 2000) for i in range(4)))
    with pytest.raises(Exception) as refused:
        _rows(ch, ("team", "3.md"), pattern="needle", bytes_max=1024)
    assert error_code(refused.value) == TOO_MANY_BYTES_CODE
    assert len(_rows(ch, ("team", "3.md"), pattern="needle", bytes_max=None)) == 4


@needs_clickhouse
@pytest.mark.parametrize(
    ("pattern", "mode", "ignore_case", "text", "hit"),
    [
        ("token", "literal", True, "TOKEN", True),
        ("to+ken", "regex", True, "TOOKEN", True),
        # RE2 folds É to é; lower() does not, so the condition keeps it by `caf` alone.
        ("café", "literal", True, "CAFÉ", True),
        # lower() leaves É and é apart, as bytes.lower() does.
        ("Éa", "regex", False, "éa", False),
        ("ÉTÉ", "regex", False, "ÉTÉ", True),
    ],
)
def test_like_terms_fold_ascii_only_as_lower_does(
    tmp_path: Path,
    pattern: str,
    mode: grep_match.Mode,
    ignore_case: bool,
    text: str,
    hit: bool,
) -> None:
    ch = _ch(tmp_path, _doc("a.md", text))
    rows = _rows(ch, ("team", "a.md"), pattern=pattern, mode=mode, ignore_case=ignore_case)
    assert [r.hit for r in rows] == [hit]
    # The candidate search compares the same way: the needles in the ASCII-lowered bytes.
    m = grep_match.build(pattern, mode, ignore_case)
    assert any(n in text.encode().lower() for n in m.needles) is hit
