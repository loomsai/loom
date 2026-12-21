"""The documents resting on a decision, as decision.record, decision.outcome and
memory.backlinks name them: readable ones only, listed up to a cap and counted, and the
sentence an answer's `next` carries."""

from __future__ import annotations

import uuid
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.knowledge.app import resting_documents as rd
from server.memory.api.models_decision import RestingDocumentOut

_D = "decision:0123456789abcdef"
_E = "decision:fedcba9876543210"


async def test_lists_twenty_readable_and_counts_readable_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links, documents

    pages = [("docs", f"page-{i:02}.md") for i in range(22)] + [
        ("private", f"page-{i}.md") for i in range(3)
    ]
    removed = ("docs", "page-07.md")
    untitled = ("docs", "page-03.md")  # deleted after its head was read
    asked: dict[str, Any] = {}

    async def resting_pages(org, namespace, keys, *, limit, ch=None):
        asked["pages"] = (org, namespace, list(keys), limit)
        return pages

    async def readable(org, targets, *, verified=False):
        return {t for t in targets if t[0] != "private"}

    async def document_heads(org, targets, *, deleted=False):
        asked["heads"] = list(targets)
        return {t: object() for t in targets if t != removed}

    async def page_documents(org, addresses, **kw):
        asked["titles"] = list(addresses)
        return [
            {
                "namespace": ns,
                "source_uri": uri,
                "title": "" if uri == "page-00.md" else uri.upper(),
            }
            for ns, uri in addresses
            if (ns, uri) != untitled
        ]

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(link_targets, "readable", readable)
    monkeypatch.setattr(link_targets, "document_heads", document_heads)
    monkeypatch.setattr(documents, "page_documents", page_documents)
    out = await rd.resting_documents("o", "n", [_D])
    assert asked["pages"] == ("o", "n", [_D], rd.RESTING_COUNTED)
    # 25 pages: 3 in a namespace the caller cannot read, 1 deleted. The heads of the
    # readable ones decide the live ones and the count; titles are read for those listed.
    live = [p for p in pages[:22] if p != removed]
    assert asked["heads"] == pages[:22] and asked["titles"] == live[:20]
    assert out.total == 21 and len(out.listed) == rd.RESTING_LISTED == 20
    assert [(d.namespace, d.source_uri) for d in out.listed] == live[:20]
    # A document with no title, or one the titles read no longer finds, is named by its
    # source_uri.
    assert out.listed[0] == RestingDocumentOut(
        namespace="docs", source_uri="page-00.md", title="page-00.md"
    )
    assert out.listed[1].title == "PAGE-01.MD" and out.listed[3].title == "page-03.md"


async def test_no_resting_page_reads_nothing_more(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.knowledge.app import link_targets
    from server.knowledge.store import document_links

    async def resting_pages(*_a: Any, **_k: Any) -> list:
        return []

    async def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("no page, no further read")

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(link_targets, "readable", never)
    assert await rd.resting_documents("o", "n", [_D]) == rd.NONE_RESTING


def _docs(n: int) -> list[RestingDocumentOut]:
    return [
        RestingDocumentOut(namespace="docs", source_uri=f"{i}.md", title=f"T{i}") for i in range(n)
    ]


def test_sentence_forms() -> None:
    tail = "Tell the user; update the ones you wrote with knowledge.upsert."
    one = rd.RestingDocuments(_docs(1), 1)
    assert one.sentence([_D]) == f"1 document rests on {_D}, which this call changed: T0. {tail}"
    three = rd.RestingDocuments(_docs(3), 3)
    assert three.sentence([_D]) == (
        f"3 documents rest on {_D}, which this call changed: T0; T1; T2. {tail}"
    )
    assert three.sentence([_D, _E]).startswith(f"3 documents rest on {_D} and {_E}, which")
    assert three.sentence([_D, _E, _D]).startswith(
        f"3 documents rest on {_D}, {_E} and {_D}, which"
    )
    many = rd.RestingDocuments(_docs(20), 25)
    assert many.sentence([_D]).endswith(f"T18; T19 and 5 more. {tail}")


async def test_resting_pages_reads_live_rests_on_edges_to_any_key(tmp_path: Path) -> None:
    from server.knowledge.domain.document_links import target_key
    from server.knowledge.store import document_links
    from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, view

    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    ch = KeptCH(
        tmp_path,
        ddl("document_links"),
        ddl("document_link_targets"),
        view("document_link_targets_mv"),
    )

    def edge(ns: str, uri: str, key: str, *, kind: str = "rests_on", dns: str = "n") -> Any:
        return document_links.link_row(
            org="o",
            namespace=ns,
            source_uri=uri,
            kind=kind,
            edge_id=str(uuid.uuid4()),
            declared_by="frontmatter",
            target_namespace=dns,
            target_uri=key,
            target_key=target_key("o", dns, key),
        )

    ended = edge("docs", "ended.md", _D)
    await document_links.insert(
        [
            edge("docs", "b.md", _D),
            edge("docs", "b.md", _E),  # one document resting on both keys is listed once
            edge("docs", "a.md", _E),
            edge("team", "c.md", _D),
            edge("docs", "other-ns.md", _D, dns="m"),
            edge("docs", "derived.md", _D, kind="derived_from"),
            ended,
        ],
        ch=ch,
    )
    await document_links.insert(
        [document_links.link_row(ended, tombstoned_at=datetime(2026, 3, 1))], ch=ch
    )
    pages = await document_links.resting_pages("o", "n", [_D, _E], limit=10, ch=ch)
    assert pages == [("docs", "a.md"), ("docs", "b.md"), ("team", "c.md")]
    assert await document_links.resting_pages("o", "n", [_D, _E], limit=2, ch=ch) == pages[:2]
    assert await document_links.resting_pages("o", "n", [], limit=10, ch=ch) == []


async def test_focus_resting_adds_the_pages_mark_rows_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a purge's focus leaves out a page whose edge to the purged decision was
    purged while a closed episode still names it, or is not a `settle` item."""
    import json

    from server.knowledge.app import anchor_reconcile
    from server.knowledge.store import document_links, document_marks

    s, t = ("team-arch", "s.md"), ("team-arch", "t.md")
    asked: dict[str, Any] = {}

    async def resting_pages(org, namespace, keys, *, limit, ch=None):
        return [s]

    async def pages_naming(org, needles, *, limit, ch=None):
        asked["needles"] = list(needles)
        return [s, t]

    async def focus(org, **kw):
        asked["focus"] = kw

    monkeypatch.setattr(document_links, "resting_pages", resting_pages)
    monkeypatch.setattr(document_marks, "pages_naming", pages_naming)
    monkeypatch.setattr(anchor_reconcile, "focus", focus)
    assert await rd.focus_resting("acme", "code-shop", [_D, _E]) == 2
    assert asked["needles"] == [json.dumps(f"code-shop/{k}") for k in (_D, _E)]
    assert asked["focus"] == {"documents": [s, t], "live_only": True, "settle": True}


def _residue_row(page: tuple[str, str], address: str) -> Any:
    from server.knowledge.domain import marks
    from server.knowledge.store.document_marks import MarkParts

    part = marks._new_part(
        marks.PartChange(
            key=address,
            kind="decision",
            channel="frontmatter",
            declared="",
            state="revised",
            change_kind="revised",
            commit="",
            author="",
            place=None,
            was=None,
        ),
        datetime(2026, 12, 1),
    )
    return MarkParts(page[0], page[1], marks.encode_parts([part]))


async def test_erased_residue_counts_rows_naming_an_address_with_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a row naming a decision that holds a row again, or a lagging one, counts
    as residue, or when the states are read more than once per namespace."""
    from server.knowledge.store import document_marks
    from server.memory.app import decision_targets

    a, b, c = "decision:000000000000000a", "decision:000000000000000b", "decision:000000000000000c"
    pages = [("team-arch", "s.md"), ("team-arch", "t.md"), ("team-arch", "u.md")]
    rows = [_residue_row(p, f"code-shop/{k}") for p, k in zip(pages, (a, b, c), strict=True)]
    reads: list[tuple[str, list[str]]] = []

    async def rows_naming(org, needles, *, outside, ch=None):
        assert needles == ['"code-shop/decision:'] and list(outside) == ["code-shop"]
        return rows

    async def key_states(org, ns, keys, **kw):
        reads.append((ns, sorted(keys)))
        return {
            a: SimpleNamespace(exists=False),
            b: SimpleNamespace(exists=True),
            c: SimpleNamespace(exists=True),  # lagging: a head ClickHouse lacks yet
        }

    monkeypatch.setattr(document_marks, "decision_rows_naming", rows_naming)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    got = await rd.erased_residue("acme", ["code-shop"])
    assert got.rows == 1 and got.pages == (pages[0],)
    assert got.addresses == {f"code-shop/{a}"}
    assert reads == [("code-shop", [a, b, c])]


async def test_erased_residue_reads_nothing_more_when_no_row_names_the_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.store import document_marks
    from server.memory.app import decision_targets

    async def rows_naming(org, needles, *, outside, ch=None):
        return []

    async def key_states(*a, **kw):
        raise AssertionError("no state read")

    monkeypatch.setattr(document_marks, "decision_rows_naming", rows_naming)
    monkeypatch.setattr(decision_targets, "key_states", key_states)
    assert (await rd.erased_residue("acme", ["code-shop"])).rows == 0
