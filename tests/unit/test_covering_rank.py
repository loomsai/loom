"""How `knowledge.covering` ranks sections: one row per section by its nearest anchor,
rows nearest first, and why the file hook leaves a row out."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.domain import covering_rank
from server.knowledge.domain.covering_rank import Candidate


def _cand(**over: Any) -> Candidate:
    row: dict[str, Any] = {
        "namespace": "docs",
        "source_uri": "notes/billing.md",
        "section_key": "k1",
        "section_path": ["Billing"],
        "section_sha256": "s" * 64,
        "anchor_key": "a1",
        "channel": "frontmatter",
        "kind": "symbol",
        "declared": "#Invoice.total",
        "path": "src/billing/invoice.py",
        "qualified_name": "billing.invoice.Invoice.total",
        "start_line": 10,
        "end_line": 20,
        "state": "fresh",
        "glob_class": "",
        "glob_rank": 0,
        "tracks": 1,
        "cited_names": [],
    }
    return Candidate.of(row | over)


def test_one_row_per_section_keeps_its_nearest_anchor() -> None:
    """Fails when a section three anchors match yields more than one row, or the row keeps
    a farther anchor than the symbol one."""
    glob = _cand(anchor_key="g", kind="glob", path="src/", glob_class="subtree", glob_rank=200)
    file = _cand(anchor_key="f", kind="file", qualified_name="", cited_names=["Invoice"])
    symbol = _cand(anchor_key="s", channel="automatic")
    other = _cand(section_key="k2", anchor_key="o", kind="file", qualified_name="")
    best = covering_rank.best_per_section([glob, file, symbol, other])
    assert sorted((c.section_key, c.anchor_key, c.rank_class) for c in best) == [
        ("k1", "s", "symbol"),
        ("k2", "o", "file"),
    ]


def test_anchor_order_inside_a_class() -> None:
    """Fails when, between two globs, the shorter literal prefix wins, or between two
    anchors of one kind the less deliberate channel wins."""
    near = _cand(anchor_key="z", kind="glob", path="src/billing/", glob_rank=767)
    far = _cand(anchor_key="a", kind="glob", path="src/", glob_rank=255)
    assert covering_rank.best_per_section([far, near]) == [near]
    inline = _cand(anchor_key="z", channel="inline")
    automatic = _cand(anchor_key="a", channel="automatic")
    frontmatter = _cand(anchor_key="b", channel="frontmatter")
    assert covering_rank.best_per_section([automatic, frontmatter, inline]) == [inline]


def _order(**over: Any) -> tuple[Any, ...]:
    fields: dict[str, Any] = {
        "rank_class": "symbol",
        "glob_rank": 0,
        "marked": False,
        "section_key": "k",
        "title": "T",
        "namespace": "docs",
        "source_uri": "a.md",
        "section_path": ["H"],
        "ordinal": 1,
    }
    return covering_rank.row_order(**(fields | over))


def test_rows_order_symbol_file_glob_then_nearer_globs_then_marked_then_section_then_title() -> (
    None
):
    """Fails when any tier of the order is skipped or swapped: class, glob rank, marked,
    section before document level, title (case-folded), then the address."""
    rows = {
        "symbol": _order(),
        "file marked": _order(rank_class="file", marked=True),
        "file": _order(rank_class="file"),
        "near glob": _order(rank_class="glob", glob_rank=767),
        "far glob marked": _order(rank_class="glob", glob_rank=255, marked=True),
        "far glob": _order(rank_class="glob", glob_rank=255),
        "far glob document": _order(rank_class="glob", glob_rank=255, section_key=""),
    }
    assert sorted(rows, key=lambda k: rows[k]) == list(rows)
    titles = {
        "alpha": _order(title="alpha"),
        "Beta": _order(title="Beta"),
        "beta b.md": _order(title="beta", source_uri="b.md"),
        "beta c.md": _order(title="beta", source_uri="c.md"),
    }
    assert sorted(titles, key=lambda k: titles[k]) == ["alpha", "Beta", "beta b.md", "beta c.md"]
    # the preamble is a section: it comes before the document level
    assert _order(section_key="^", section_path=[]) < _order(section_key="", section_path=[])


def _why(**over: Any) -> str:
    fields: dict[str, Any] = {
        "namespace": "col-other",
        "hook_scope": {"code-acme-app", "team"},
        "own_repository_document": True,
        "repo_path": ".claude/rules/sql.md",
        "client": "",
        "kind": "glob",
        "anchor_path": "",
    }
    return covering_rank.not_in_hook(**(fields | over))


def test_not_in_hook_precedence() -> None:
    """Fails when a reason that holds is answered before one listed above it: a row outside
    the hook scope says so first, then a file the host loads, then a glob with no prefix."""
    assert _why() == "not_taken_up"
    assert _why(namespace="team") == "host_loaded"
    assert _why(namespace="team", repo_path="docs/specs/auth.md") == "glob_without_prefix"
    assert _why(namespace="team", repo_path="docs/a.md", anchor_path="src/") == ""
    assert _why(namespace="team", repo_path="docs/a.md", kind="file") == ""


def test_host_loaded_needs_this_repositorys_document() -> None:
    """Fails when a rules file of another repository, or of none, is left out of the
    hook: only the checkout the session runs in is loaded by the host."""
    assert _why(namespace="team", own_repository_document=False, anchor_path="src/") == ""


@pytest.mark.parametrize(
    ("client", "path", "loaded"),
    [
        ("claude-code", "CLAUDE.md", True),
        ("claude-code", "AGENTS.md", False),
        ("codex", "AGENTS.md", True),
        ("codex", "CLAUDE.md", False),
        ("", "AGENTS.md", True),
        ("", "CLAUDE.local.md", True),
    ],
)
def test_host_loaded_follows_the_client(client: str, path: str, loaded: bool) -> None:
    """Fails when a file one client loads is left out of another client's hook, or an
    unknown client keeps a file either client loads."""
    why = _why(namespace="team", client=client, repo_path=path, kind="file", anchor_path=path)
    assert (why == "host_loaded") is loaded


def test_enclosing_names_nearest_first() -> None:
    """Fails when a containing name is missed (`.` or `::`), the order is not nearest
    first, or more than four are answered."""
    assert covering_rank.enclosing("pkg.Invoice.total") == ["pkg.Invoice", "pkg"]
    assert covering_rank.enclosing("auth::token::verify") == ["auth::token", "auth"]
    assert covering_rank.enclosing("verify") == []
    assert covering_rank.enclosing("a.b.c.d.e.f") == ["a.b.c.d.e", "a.b.c.d", "a.b.c", "a.b"]


_HEADERS: dict[covering_rank.PieceKind, str] = {
    "mark": "Marked sections in a.md (Loom):",
    "row": "Docs covering src/a.py (Loom):",
}


def _row(n: int) -> covering_rank.Piece:
    return covering_rank.Piece("row", (f"  - docs/{n}.md › Section {n} (covers this file)",))


def test_fit_keeps_whole_text_or_pointer_never_cut() -> None:
    """Fails when a text is cut to fit, when a row past the budget is kept while an
    earlier one is not, or when a budget of 0 keeps anything (FR-22)."""
    rows = [_row(1), _row(2), _row(3)]
    text = "    " + "word " * 20
    whole = covering_rank.tokens("\n".join([_HEADERS["row"], *(r.lines[0] for r in rows), text]))

    def fit(text: str, budget: int) -> covering_rank.Fit:
        return covering_rank.fit_documents(
            headers=_HEADERS, pieces=rows, text=text, text_row=0, budget=budget
        )

    assert fit(text, whole) == covering_rank.Fit(0, 3, True)
    # one token short: the rows stay and the pointer prints in place of the text
    assert fit(text, whole - 1) == covering_rank.Fit(0, 3, False)
    assert fit("", 30).rows_kept == 2
    assert fit(text, 0) == covering_rank.Fit(0, 0, False)


def test_fit_counts_each_header_once_marks_first() -> None:
    """Fails when the marks of a file read are not budgeted before the covering rows, or a
    header is paid per piece."""
    marks = [
        covering_rank.Piece("mark", (f"  - a.md › M{n}: (code_state=changed)",)) for n in range(2)
    ]
    lines = [_HEADERS["mark"], *(m.lines[0] for m in marks), _HEADERS["row"], _row(1).lines[0]]
    exact = covering_rank.tokens("\n".join(lines))

    def kept(budget: int) -> tuple[int, int]:
        fit = covering_rank.fit_documents(
            headers=_HEADERS, pieces=[*marks, _row(1)], text="", text_row=None, budget=budget
        )
        return fit.marks_kept, fit.rows_kept

    assert kept(exact) == (2, 1)
    assert kept(exact - 1) == (2, 0)


def test_a_text_is_read_only_when_its_offsets_can_fit() -> None:
    """Fails when a section whose parse offsets exceed the budget would be read, or one
    with unknown offsets."""
    assert covering_rank.fits_before_read("x" * 40, (100, 500), 300)
    assert not covering_rank.fits_before_read("x" * 40, (0, 1200), 300)
    assert not covering_rank.fits_before_read("x", (0, 0), 300)


def test_hook_text_blanks_markers_and_indents() -> None:
    body = "\nFirst line.   \n\n\n<!-- loom:covers src/a.py -->\nSecond.\n\n"
    assert covering_rank.hook_text(body) == "    First line.\n\n    Second."


def test_hook_text_reads_a_leading_rule_as_a_thematic_break() -> None:
    """Fails when a section that opens with `---` and has another one later is read as
    frontmatter, so the marker lines between the two reach the hook."""
    body = "---\n\n<!-- loom:covers src/a.py -->\n\nBody.\n\n---\n\nMore.\n"
    assert covering_rank.hook_text(body) == "    ---\n\n    Body.\n\n    ---\n\n    More."
