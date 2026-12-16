"""`knowledge.covering` as an op and its rows: exactly one of path and symbol, checked
by the handler after the gate; one row per section, counted before the limit, and only
the rows kept built; a row only for a live, served document; the nearest anchor, the
section's mark, where it is and why the file hook leaves it out; each read bounded, and
noted only when its bound cut it."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain import anchor_globs
from server.code.domain.anchor import Definition
from server.code.domain.index.repo_documents import KIND_TAG
from server.core import ch_params
from server.core.errors import ValidationError
from server.knowledge.api.models_covering import KnowledgeCoveringInput
from server.knowledge.app import covering, hit_documents
from server.knowledge.domain.covering_rank import CANDIDATES_MAX, DEFINITIONS_READ_MAX
from server.observability import degradations
from server.operations.base import Role
from server.operations.registry import ALL_OPERATIONS
from server.settings.catalog import OP_BUDGETS_P99_MS
from server.transport.mcp_tools import listed_ops
from tests.unit._covering_world import (
    ORG,
    RID,
    SESSION,
    TRUNK,
    World,
    anchor_row,
    page_document,
)
from tests.unit._covering_world import world as world
from tests.unit._served_marks import mark
from tests.unit.withheld_copies import withhold


def _input(**over: Any) -> KnowledgeCoveringInput:
    return KnowledgeCoveringInput(**({"org": ORG, "namespace": SESSION, "repo": "w"} | over))


@pytest.mark.parametrize("named", [{}, {"path": "src/a.py", "symbol": "Invoice"}, {"path": " "}])
async def test_path_or_symbol_is_checked_after_the_gate(
    world: World, named: dict[str, str]
) -> None:
    """Fails when the model refuses the shape (a 422 before the namespace gate), or the
    handler answers neither or both with anything but `path_or_symbol`."""
    body = _input(**named)
    with pytest.raises(ValidationError) as refused:
        await covering.handle_knowledge_covering(body)
    assert refused.value.message == "name exactly one of path and symbol"
    assert refused.value.extra == {"reason": "path_or_symbol", "fields": ["path", "symbol"]}
    assert world.calls == []


def test_registered_viewer_experimental_unlisted_budgeted() -> None:
    """Fails when the op is not registered as an idempotent viewer read, leaves the
    experimental maturity, joins an MCP roster or has no budget of 150 ms."""
    (op,) = [o for o in ALL_OPERATIONS if o.name == "knowledge.covering"]
    assert (op.required_role, op.maturity, op.idempotent) == (Role.VIEWER, "experimental", True)
    for toolset in ("core", "coding", "all"):
        assert "knowledge.covering" not in {o.name for o in listed_ops(toolset)}
    assert OP_BUDGETS_P99_MS["knowledge.covering"] == 150


async def _rows(**kw: Any) -> Any:
    return await covering.handle_knowledge_covering(_input(**kw))


async def test_one_row_per_section_counted_before_the_limit(world: World) -> None:
    """Fails when a section three anchors match counts more than once, `total` counts
    after the cut, or the nearest anchor is not the row's."""
    world.anchors = [
        anchor_row("doc://a.md", anchor_key="g", kind="glob", path="src/", glob_rank=255),
        anchor_row("doc://a.md", anchor_key="f", kind="file", qualified_name=""),
        anchor_row("doc://a.md", anchor_key="s"),
        anchor_row("doc://b.md", kind="file", qualified_name=""),
        anchor_row("doc://c.md", kind="glob", path="", glob_rank=-2),
    ]
    world.documents = [page_document(f"doc://{n}.md") for n in "abc"]
    out = await _rows(path="src/billing/invoice.py", limit=2)
    assert out.total == 3
    assert [(r.source_uri, r.rank_class, r.anchor.kind) for r in out.rows] == [
        ("doc://a.md", "symbol", "symbol"),
        ("doc://b.md", "file", "file"),
    ]
    (asked,) = world.asked("candidates")
    assert asked["paths"] == ["src/billing/invoice.py"]
    assert ("src/billing/", "#subtree:") in asked["points"]


async def test_only_the_rows_kept_are_built(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a row past the limit is built (its code state, mark and location): a
    document with many anchored sections would cost every section's row."""
    world.anchors = [
        anchor_row("doc://a.md", section_key=f"k{i:02d}", section_path=[f"S{i:02d}"])
        for i in range(30)
    ]
    world.documents = [page_document("doc://a.md")]
    built: list[Any] = []
    view = covering._view

    def counted(*args: Any) -> Any:
        built.append(args)
        return view(*args)

    monkeypatch.setattr(covering, "_view", counted)
    out = await _rows(path="src/billing/invoice.py", limit=3)
    assert (out.total, [r.section for r in out.rows]) == (30, ["S00", "S01", "S02"])
    assert len(built) == 3


async def test_the_anchor_read_is_noted_only_when_its_bound_cut_it(world: World) -> None:
    """Fails when a read that held exactly CANDIDATES_MAX anchors is noted as cut, one
    that held more is not, or more than CANDIDATES_MAX anchors are kept."""
    world.anchors = [
        anchor_row("doc://a.md", anchor_key=f"a{i}", section_key=f"k{i}")
        for i in range(CANDIDATES_MAX)
    ]
    world.documents = [page_document("doc://a.md")]
    degradations.begin()
    out = await _rows(path="src/billing/invoice.py")
    assert world.asked("candidates")[-1]["limit"] == CANDIDATES_MAX + 1
    assert out.total == CANDIDATES_MAX
    assert not any("anchors_capped" in n for n in degradations.current())
    world.anchors.append(anchor_row("doc://a.md", anchor_key="past", section_key="past"))
    degradations.begin()
    out = await _rows(path="src/billing/invoice.py")
    assert out.total == CANDIDATES_MAX
    assert "knowledge.covering: anchors_capped (2000)" in degradations.current()


async def test_a_document_not_served_is_neither_returned_nor_counted(world: World) -> None:
    """Fails when an anchor left by a deleted document or a document deleted at its
    Postgres head comes back, even with an empty title."""
    world.anchors = [anchor_row(f"doc://{n}.md") for n in ("live", "gone", "headless")]
    world.documents = [page_document("doc://live.md"), page_document("doc://headless.md")]
    world.postgres = True
    world.deleted = {(SESSION, "doc://headless.md")}
    out = await _rows(path="src/billing/invoice.py")
    assert ([r.source_uri for r in out.rows], out.total) == (["doc://live.md"], 1)
    world.postgres = False
    out = await _rows(path="src/billing/invoice.py")
    assert out.total == 2


async def test_a_withheld_copy_is_neither_read_returned_nor_counted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the page of a lookup reads, returns or counts a copy whose source
    passed the withhold bound: it goes through `hit_documents.page_rows`."""
    copy = withhold(ORG, SESSION)
    world.anchors = [anchor_row("doc://live.md"), anchor_row(copy)]
    world.documents = [page_document("doc://live.md"), page_document(copy)]
    asked: list[tuple[str, str]] = []

    async def page_documents(org: str, addresses: list[tuple[str, str]]) -> list[Any]:
        asked.extend(addresses)
        return [d for d in world.documents if (d["namespace"], d["source_uri"]) in addresses]

    monkeypatch.setattr(covering, "page_rows", hit_documents.page_rows)
    monkeypatch.setattr(hit_documents.documents, "page_documents", page_documents)
    out = await _rows(path="src/billing/invoice.py")
    assert ([r.source_uri for r in out.rows], out.total) == (["doc://live.md"], 1)
    assert asked == [(SESSION, "doc://live.md")]


async def test_a_marked_section_comes_first_with_its_mark_and_location(world: World) -> None:
    """Fails when, in one class, an unmarked section ranks above a marked one, the mark
    is not the section's, or the location does not name the section."""
    world.anchors = [
        anchor_row("doc://a.md", section_key="k1", section_path=["Alpha"]),
        anchor_row("doc://b.md", section_key="k2", section_path=["Beta", "Total"]),
    ]
    world.documents = [
        page_document("doc://a.md", title="Alpha doc"),
        page_document("doc://b.md", title="Beta doc"),
    ]
    world.marks = {(SESSION, "doc://b.md"): (mark(section_key="k2"), mark(section_key="k9"))}
    out = await _rows(path="src/billing/invoice.py")
    assert [r.source_uri for r in out.rows] == ["doc://b.md", "doc://a.md"]
    marked, plain = out.rows
    assert marked.mark is not None and marked.mark.mark_id == "m1"
    assert marked.location == "[doc://b.md] Beta doc › Beta › Total"
    assert marked.section == "Beta > Total"
    assert plain.mark is None and plain.location == "[doc://a.md] Alpha doc › Alpha"
    assert (plain.in_hook, plain.not_in_hook) == (True, "")


async def test_a_row_reads_the_marks_of_its_own_section_key(world: World) -> None:
    """Fails when a row reads the guidance of a sibling section on the same heading path,
    or the document-level row reads the preamble's mark, both filed under one path."""
    world.anchors = [
        anchor_row("doc://a.md", section_key="k1", section_path=["Billing"]),
        anchor_row("doc://a.md", section_key="k2", section_path=["Billing"]),
        anchor_row("doc://a.md", section_key="", section_path=[], kind="file"),
    ]
    world.documents = [page_document("doc://a.md")]
    world.marks = {
        (SESSION, "doc://a.md"): (
            mark(mark_id="first", section_key="k1", section_path=("Billing",)),
            mark(mark_id="preamble", section_key="^", section_path=()),
        )
    }
    out = await _rows(path="src/billing/invoice.py")
    read = sorted(
        (r.section, r.mark.mark_id if r.mark else "", r.use_guidance.freshness.code)
        for r in out.rows
    )
    assert read == [
        ("", "", "not_applicable"),
        ("Billing", "", "not_applicable"),
        ("Billing", "first", "changed"),
    ]


def test_a_row_carries_its_sections_code_mark_the_demoting_one_first() -> None:
    """Fails when a section's row carries a source mark, the document level carries its
    source mark beside a code mark, or of two code marks the one that does not demote
    wins."""
    plain = mark(mark_id="plain", section_key="k1", demotes=False)
    demoting = mark(mark_id="demoting", section_key="k1")
    source_here = mark(mark_id="source-k1", section_key="k1", cause="source")
    doc_source = mark(mark_id="doc-source", section_key="", cause="source")
    doc_code = mark(mark_id="doc-code", section_key="", demotes=False)
    kept = covering._section_marks([plain, source_here, demoting, doc_source, doc_code])
    assert {k: m.mark_id for k, m in kept.items()} == {"k1": "demoting", "": "doc-code"}
    only_source = covering._section_marks([doc_source, source_here])
    assert {k: m.mark_id for k, m in only_source.items()} == {"": "doc-source"}


async def test_this_repositorys_rules_file_is_host_loaded(world: World) -> None:
    """Fails when a `.claude/rules/` document of the repository looked up is offered to the
    hook, or a namespace outside the hook scope is not named first."""
    own = f"repo-doc:{RID}:.claude/rules/sql.md"
    world.anchors = [
        anchor_row(own, namespace=TRUNK, kind="file", qualified_name=""),
        anchor_row("doc://named.md", namespace="col-named"),
    ]
    world.documents = [
        page_document(own, namespace=TRUNK, tags=[f"repo:{RID}", KIND_TAG]),
        page_document("doc://named.md", namespace="col-named"),
    ]
    out = await _rows(path="src/billing/invoice.py", namespaces=["col-named"])
    reasons = {r.source_uri: (r.in_hook, r.not_in_hook) for r in out.rows}
    assert reasons == {
        own: (False, "host_loaded"),
        "doc://named.md": (False, "not_taken_up"),
    }
    (row,) = [r for r in out.rows if r.source_uri == own]
    assert (row.text_owner.kind, row.location) == ("repository", ".claude/rules/sql.md › Billing")


async def test_a_symbol_reads_each_definition_its_enclosing_names_and_its_files(
    world: World,
) -> None:
    """Fails when a symbol lookup misses a definition the name resolves to, the names that
    enclose it, its file's file anchors or its file's glob buckets, or does not hand the
    file `path#Name` names to the definitions read."""
    world.definitions = [
        Definition(path="src/b.py", qualified_name="b.Invoice.total", name="total"),
        Definition(path="src/a.py", qualified_name="a.Invoice.total", name="total"),
        Definition(path="src/c.py", qualified_name="c.Other.total", name="total"),
    ]
    world.anchors = [anchor_row("doc://a.md")]
    world.documents = [page_document("doc://a.md")]
    await _rows(symbol="Invoice.total")
    (asked,) = world.asked("candidates")
    assert asked["paths"] == []
    assert asked["files"] == ["src/a.py", "src/b.py"]
    points = set(asked["points"])
    for f, q in [("a", "a.Invoice.total"), ("a", "a.Invoice"), ("a", "a"), ("b", "b.Invoice")]:
        assert (f"src/{f}.py", q) in points
    assert {("src/a.py", ""), ("src/b.py", ""), ("src/", "#subtree:")} <= points
    assert not any(p == "src/c.py" for p, _ in points)
    await _rows(symbol="./src/b.py#Invoice.total")
    assert world.asked("definitions")[-1] == {
        "mention": "Invoice.total",
        "file": "src/b.py",
        "limit": DEFINITIONS_READ_MAX,
    }
    assert world.asked("candidates")[-1]["files"] == ["src/b.py"]


async def test_an_unknown_symbol_answers_no_row(world: World) -> None:
    """Fails when a symbol the index does not hold is an error, or reads anchors."""
    out = await _rows(symbol="Nowhere")
    assert (out.rows, out.total, out.code_namespace) == ([], 0, TRUNK)
    assert world.asked("candidates") == []


def _defs(qualified: str, n: int) -> list[Definition]:
    return [
        Definition(path=f"src/m{i:03d}.py", qualified_name=f"m{i:03d}.{qualified}", name="total")
        for i in range(n)
    ]


async def test_definitions_of_the_bare_name_alone_spend_no_bound(world: World) -> None:
    """Fails when the definitions read is handed the bare name alone, so that the
    definitions of `total` sorting before `Invoice.total` fill its bound and the lookup
    answers no row, or when `path#Name` loses its file's definition behind those of other
    files."""
    target = Definition(path="src/z/invoice.py", qualified_name="z.Invoice.total", name="total")
    world.definitions = [*_defs("Other.total", DEFINITIONS_READ_MAX), target]
    world.anchors = [anchor_row("doc://a.md")]
    world.documents = [page_document("doc://a.md")]
    degradations.begin()
    out = await _rows(symbol="Invoice.total")
    assert world.asked("candidates")[-1]["files"] == ["src/z/invoice.py"]
    assert out.total == 1
    world.definitions = [*_defs("Invoice.total", DEFINITIONS_READ_MAX), target]
    await _rows(symbol="src/z/invoice.py#Invoice.total")
    assert world.asked("candidates")[-1]["files"] == ["src/z/invoice.py"]
    assert not any("symbol_definitions_capped" in n for n in degradations.current())


async def test_a_symbol_read_is_bounded_and_noted_when_cut(world: World) -> None:
    """Fails when the definitions read carries no bound, a read its bound did not cut is
    noted, or one it cut is not, also when its rows collapse to fewer definitions than
    the bound (overloads): a definition past the cut names the symbol."""
    world.definitions = _defs("Invoice.total", 10)
    degradations.begin()
    await _rows(symbol="Invoice.total")
    assert world.asked("definitions")[-1]["limit"] == DEFINITIONS_READ_MAX
    assert len(world.asked("candidates")[-1]["files"]) == 10
    assert not any("symbol_definitions_capped" in n for n in degradations.current())
    world.definitions_cut = True
    degradations.begin()
    await _rows(symbol="Invoice.total")
    assert "knowledge.covering: symbol_definitions_capped (10)" in degradations.current()


async def test_a_symbol_in_many_deep_files_keeps_the_definitions_whose_points_fit(
    world: World,
) -> None:
    """Fails when the points of a symbol defined in 50 deep files are bound past one form
    field (ClickHouse refuses the statement), the definitions kept are not the first in
    path order, or the cut is not noted."""
    deep = "services/svc{:02d}/modules/core/src/main/java/com/acme/platform/web/Handler.java"
    world.definitions = [
        Definition(path=deep.format(i), qualified_name="Handler.handle", name="handle")
        for i in range(50)
    ]
    world.anchors = [anchor_row("doc://a.md")]
    world.documents = [page_document("doc://a.md")]
    degradations.begin()
    await _rows(symbol="Handler.handle")
    (asked,) = world.asked("candidates")
    assert ch_params.fits(asked["points"])
    kept = len(asked["files"])
    assert 0 < kept < 50 and asked["files"] == [deep.format(i) for i in range(kept)]
    assert f"knowledge.covering: symbol_definitions_capped ({kept})" in degradations.current()


async def test_a_path_too_deep_for_one_parameter_reads_no_anchor(world: World) -> None:
    """Fails when the buckets of a path made too deep for one form field reach the anchor
    read (ClickHouse refuses the statement), or the lookup answers without a note."""
    path = "/".join(["d" * 20] * 45) + "/x.y.z.py"
    assert len(path) <= 1024 and not ch_params.fits(anchor_globs.buckets(path))
    world.anchors = [anchor_row("doc://a.md")]
    world.documents = [page_document("doc://a.md")]
    degradations.begin()
    out = await _rows(path=path)
    assert (out.rows, out.total) == ([], 0)
    assert world.asked("candidates") == []
    assert any("path_buckets_capped" in n for n in degradations.current())
