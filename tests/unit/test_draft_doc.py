"""A module's document drafted from the code index, its pure parts: the scope a path
names, which symbols are public in which language, the section caps, the Markdown with
its frontmatter, citations and inline anchors, the digest that says whether a draft's
inputs changed, the addresses and the change note."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.code.domain import draft_doc as dd
from server.code.domain.anchor_globs import matches
from server.code.domain.index.test_gate import is_test_path
from server.core.yaml_shape import load_mapping
from server.knowledge.domain.anchor_grammar import (
    EXPLICIT_ANCHORS_MAX,
    INLINE_COVERS,
    AnchorRules,
    Declared,
    parse_document,
    parse_entry,
)
from server.knowledge.domain.frontmatter import read_frontmatter
from server.knowledge.domain.section_split import frontmatter_block

COMMIT = "4be1c2d0a9f3" + "0" * 28
GITHUB = "https://github.com/acme/shop/blob/{branch}/{path}"
UPLOAD = dd.Scope("services/upload", is_dir=True)


def _symbol(qn: str, kind: str = "function", start: int = 1, end: int = 2, **kw: Any) -> dict:
    name = re.split(r"::|\.", qn)[-1]
    row = {"qualified_name": qn, "name": name, "kind": kind, "start_line": start, "end_line": end}
    return {"symbol_id": qn, "path": "a.py", "signature": "", "doc_comment": "", **row, **kw}


def _fact(section: str, text: str, path: str = "a.py", start: int = 1, **kw: Any) -> dd.Fact:
    return dd.Fact(section, text, path, start, kw.pop("end", start), **kw)


def _doc(**kw: Any) -> dd.DocText:
    base: dict[str, Any] = {
        "scope": UPLOAD,
        "repo_label": "acme/shop",
        "repo_ref": "github.com/acme/shop",
        "commit": COMMIT,
        "purpose_from": "none",
        "purpose": (),
        "cut": dd.cut([]),
        "public_heading": "Public symbols",
        "decisions": (),
        "decisions_more": 0,
        "undecided": 0,
        "undecided_url": "/memories?namespace=code-shop&stage=proposed",
        "link": dd.citation_link("", forge="", commit=COMMIT),
    }
    return dd.DocText(**{**base, **kw})


def _frontmatter(content: str) -> dict[str, Any]:
    start, end, _ = frontmatter_block(content)
    return load_mapping(content[start:end])[1]


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        ("./a/b/", "a/b"),
        ("/", ""),
        (".", ""),
        ("", ""),
        ("a//b", "a/b"),
        (" src ", "src"),
        ("a" * 1024, "a" * 1024),
    ],
)
def test_normalize_path(raw: str, want: str) -> None:
    assert dd.normalize_path(raw) == want


@pytest.mark.parametrize("raw", ["a/../b", "a/./b", "a\x00", "a\x7fb", "a" * 1025])
def test_normalize_path_refuses_segments_controls_and_length(raw: str) -> None:
    with pytest.raises(ValueError):
        dd.normalize_path(raw)


@pytest.mark.parametrize(
    ("raw", "is_dir"),
    [
        ("bindings/c#", True),
        ("bindings/c#/Program.cs", False),
        ("a\\b", True),
        ("a\\b.py", False),
        ("!x", True),
        ("!x.py", False),
        ("/ lead", True),
        ("'q'", False),
        ("a /", False),
        ("app/[slug]/*?{x}", True),
        ("[x].py", False),
        ("a" * 197, True),
    ],
)
def test_the_paths_glob_is_read_as_written_and_covers_its_literal_path(
    raw: str, is_dir: bool
) -> None:
    """The `paths` entry, as the frontmatter reader strips it, is a glob the anchor
    grammar reads that matches the scope's file or a file under its directory, and not
    the same path under another directory, a root file's included."""
    scope = dd.Scope(dd.normalize_path(raw), is_dir)
    (key, entries), *_ = read_frontmatter(dd.render(_doc(scope=scope))[1]).anchors
    declared = parse_entry(entries[0])
    assert key == "paths" and isinstance(declared, Declared)
    path = f"{scope.path}/x.py" if is_dir else scope.path
    assert declared.glob is not None and matches(declared.glob, path)
    assert not matches(declared.glob, f"sub/{path}")


@pytest.mark.parametrize("path", ["a/b.py", "a" * 1024])
def test_a_file_path_without_glob_syntax_is_a_file_entry(path: str) -> None:
    scope = dd.Scope(path, is_dir=False)
    (_, entries), *_ = read_frontmatter(dd.render(_doc(scope=scope))[1]).anchors
    declared = parse_entry(entries[0])
    assert isinstance(declared, Declared) and (declared.kind, declared.path) == ("file", path)


@pytest.mark.parametrize(
    ("path", "is_dir", "fault"),
    [
        ("a" * 197, True, ""),
        ("a" * 198, True, "glob_too_long"),
        ("[" * 65, True, ""),
        ("[" * 66, True, "glob_too_long"),
        ("a" * 1024, False, ""),
        ("#" + "a" * 195, False, ""),
        ("#" + "a" * 196, False, "glob_too_long"),
    ],
)
def test_paths_entry_fault_names_an_entry_the_grammar_refuses(
    path: str, is_dir: bool, fault: str
) -> None:
    """A directory's glob adds `/**` and a root file's `{,/}`; each escaped bracket
    counts three. A plain file path is bounded only by the entry's 1,024 characters."""
    assert dd.paths_entry_fault(dd.Scope(path, is_dir)) == fault


def test_a_scope_covers_its_files_only() -> None:
    assert UPLOAD.covers("services/upload/api.py")
    assert not UPLOAD.covers("services/uploads_legacy/x.py")
    assert (UPLOAD.key, UPLOAD.prefix, UPLOAD.exact) == ("services/upload", "services/upload/", "")
    root = dd.scope_of("", file_at_path=True)
    assert (root.is_dir, root.key, root.covers("x.py")) == (True, "/", True)
    file = dd.scope_of("services/upload/api.py", file_at_path=True)
    assert file.covers("services/upload/api.py")
    assert not file.covers("services/upload/api.pyc")


@pytest.mark.parametrize(
    ("lang", "qn", "exported", "want"),
    [
        ("python", "m::Foo", None, True),
        ("python", "m::_foo", None, False),
        ("python", "m::Foo::bar", None, False),
        ("python", "m::Foo", frozenset({"Bar"}), False),
        ("python", "m::_private", frozenset({"_private"}), True),
        ("go", "p::Serve", None, True),
        ("go", "p::serve", None, False),
        ("go", "p::Server::Run", None, False),
        ("typescript", "m::Foo", None, None),
        ("javascript", "m::Foo", None, None),
        ("rust", "m::Foo", None, None),
    ],
)
def test_is_public_by_language(
    lang: str, qn: str, exported: frozenset[str] | None, want: bool | None
) -> None:
    assert dd.is_public(_symbol(qn), lang, exported=exported) is want


@pytest.mark.parametrize(
    ("signature", "want"),
    [
        ('["A", "B"]', frozenset({"A", "B"})),
        ('("A",)', frozenset({"A"})),
        ('["A", "B"', None),
        ('base + ["A"]', None),
        ("[1]", None),
    ],
)
def test_all_names_reads_a_literal_list_only(signature: str, want: frozenset[str] | None) -> None:
    rows = [_symbol("m::Foo"), _symbol("m::__all__", "const", signature=signature)]
    assert dd.all_names(rows) == want
    assert dd.all_names([_symbol("m::Foo")]) is None


def test_top_level_by_span_for_other_languages() -> None:
    rows = [
        _symbol("acme", "namespace", 1, 100),
        _symbol("acme::Store", "class", 2, 40),
        _symbol("acme::Store::put", "function", 5, 9),
        _symbol("acme::open", "function", 50, 60),
        _symbol("acme::Store::Inner", "struct", 10, 20),
    ]
    got = [s["qualified_name"] for s in dd.top_level(rows, "cpp")]
    assert got == ["acme", "acme::Store", "acme::open"]


def test_public_symbols_of_a_mixed_module_are_top_level() -> None:
    py = [_symbol("m::Foo", "class"), _symbol("m::_hidden"), _symbol("m::Foo::put")]
    ts = [_symbol("w::render", path="w.ts"), _symbol("w::render::inner", path="w.ts")]
    test = [_symbol("t::test_it", path="tests/test_m.py")]
    files = {"m.py": py, "w.ts": ts, "tests/test_m.py": test}
    langs = {"m.py": "python", "w.ts": "typescript", "tests/test_m.py": "python"}
    chosen, heading = dd.public_symbols(files, langs, is_test=is_test_path)
    assert [s["qualified_name"] for s in chosen] == ["m::Foo", "w::render"]
    assert heading == "Top-level symbols"
    _, heading = dd.public_symbols({"m.py": py}, langs, is_test=is_test_path)
    assert heading == "Public symbols"


def test_public_facts_rank_by_fan_in_and_cite_the_span() -> None:
    a = _symbol("m::Alpha", "class", 3, 9, doc_comment="Holds a thing. More text.")
    b = _symbol("m::Beta", "function", 12, 14)
    facts = dd.public_facts([a, b], {"m::Beta": 7})
    assert [f.text for f in sorted(facts, key=lambda f: f.rank)] == [
        "`Beta` (function)",
        "`Alpha` (class): Holds a thing",
    ]
    assert (facts[0].path, facts[0].start, facts[0].end, facts[0].symbol) == (
        "a.py",
        3,
        9,
        "m::Alpha",
    )


def test_callers_and_callees_outside_the_scope() -> None:
    edges = [
        {
            "from_qualified_name": "billing.x::run",
            "to_qualified_name": "upload.api::handle",
            "path": "services/billing/x.py",
            "line": 7,
        },
        {
            "from_qualified_name": "billing.x::run",
            "to_qualified_name": "upload.api::handle",
            "path": "services/billing/x.py",
            "line": 3,
        },
        {
            "from_qualified_name": "upload.api::put",
            "to_qualified_name": "upload.api::handle",
            "path": "services/upload/api.py",
            "line": 2,
        },
    ]
    (fact,) = dd.called_by_facts(edges, UPLOAD)
    assert (fact.text, fact.path, fact.start, fact.rank[0]) == (
        "`billing.x::run` calls `upload.api::handle`",
        "services/billing/x.py",
        3,
        -2,
    )
    sites = {"s3": 2, "own": 1, "library": 5}
    spans = {
        "s3": {
            "qualified_name": "store.s3::S3::put",
            "path": "store/s3.py",
            "start_line": 20,
            "end_line": 30,
        },
        "own": {
            "qualified_name": "upload.api::x",
            "path": "services/upload/api.py",
            "start_line": 1,
            "end_line": 2,
        },
    }
    (fact,) = dd.calls_into_facts(sites, spans, UPLOAD)
    assert (fact.text, fact.path, fact.start, fact.end) == (
        "`S3::put`, called from 2 places here",
        "store/s3.py",
        20,
        30,
    )


def test_tests_name_their_files_and_cite_the_first_test() -> None:
    rows = [
        {"src_path": "a.py", "test_path": "tests/test_a.py", "methods": ["path_convention"]},
        {"src_path": "b.py", "test_path": "tests/test_a.py", "methods": ["coverage"]},
        {"src_path": "a.py", "test_path": "tests/test_z.py", "methods": ["include_graph"]},
    ]
    facts = dd.test_facts(rows, {"tests/test_a.py": (4, 9)})
    assert [(f.text, f.start, f.end) for f in facts] == [
        ("`tests/test_a.py` tests 2 files here (coverage, path_convention)", 4, 9),
        ("`tests/test_z.py` tests 1 file here (include_graph)", 1, 1),
    ]


def test_entry_points_need_a_line() -> None:
    facets = [
        {"facet_kind": "http_route", "name": "GET /upload", "path": "a.py", "line": 7},
        {"facet_kind": "command", "name": "sync", "path": "a.py", "line": 0},
        {"facet_kind": "decorator", "name": "app.get", "path": "a.py", "line": 7},
    ]
    assert [f.text for f in dd.entry_point_facts(facets)] == ["`GET /upload` (HTTP route)"]


def test_cut_keeps_the_caps_and_counts_the_rest() -> None:
    public = [_fact("public", f"`f{i}` (function)", rank=(i,)) for i in range(61)]
    entries = [_fact("entry_points", f"`e{i}` (command)", rank=(i,)) for i in range(51)]
    c = dd.cut([*public, *entries])
    assert (len(c.listed["public"]), c.more["public"]) == (60, 1)
    assert (len(c.listed["entry_points"]), c.more["entry_points"]) == (50, 1)
    assert c.listed["public"][0].text == "`f0` (function)"
    kept = dd.without(c, {public[0]})
    assert (len(kept.listed["public"]), kept.more["public"]) == (59, 1)
    _, content = dd.render(_doc(cut=c))
    assert content.count("- and 1 more") == 2


def test_render_prints_the_header_sections_and_empty_lines() -> None:
    title, content = dd.render(_doc(unread=frozenset({"called_by"})))
    assert title == "services/upload"
    assert (
        "Drafted by Loom from the code index at `4be1c2d0a9f3`. It describes what the code "
        "does; the Decisions section says why where a decision was recorded."
    ) in content
    headings = re.findall(r"^## (.+)$", content, flags=re.M)
    assert headings == [
        "Purpose",
        "Entry points",
        "Public symbols",
        "Called by",
        "Calls into",
        "Tests",
        "Decisions",
    ]
    assert "Purpose: not stated in the code." in content
    assert content.count("None found in the index.") == 5
    assert "Not read this time: the code index did not answer. Redraft to fill it." in content
    assert dd.render(_doc(scope=dd.Scope("", is_dir=True)))[0] == "acme/shop"


def test_render_purpose_headings() -> None:
    sentences = (
        _fact("purpose", "Stores uploads.", "s/__init__.py", 1, end=3),
        _fact("purpose", "It retries.", "s/__init__.py", 1, end=3),
    )
    _, content = dd.render(_doc(purpose_from="docstring", purpose=sentences))
    assert "## Purpose\n\nStores uploads. It retries. (s/\\_\\_init\\_\\_.py:1-3)\n" in content
    _, content = dd.render(_doc(purpose_from="model", purpose=sentences[:1]))
    assert "## Purpose (written by a model from the facts below)\n" in content
    _, content = dd.render(_doc(purpose_from="model", purpose=()))
    assert "## Purpose\n\nPurpose: not stated in the code." in content


def test_render_links_each_citation_to_the_commit() -> None:
    cut = dd.cut([_fact("public", "`F` (class)", start=3, end=9), _fact("tests", "`t`", start=4)])
    link = dd.citation_link(GITHUB, forge="github", commit=COMMIT)
    _, content = dd.render(_doc(cut=cut, link=link))
    assert f"[a.py:3-9](https://github.com/acme/shop/blob/{COMMIT}/a.py#L3-L9)" in content
    assert f"[a.py:4](https://github.com/acme/shop/blob/{COMMIT}/a.py#L4)" in content
    plain = dd.citation_link(GITHUB, forge="", commit=COMMIT)
    assert plain("a.py", 3, 9) == f"https://github.com/acme/shop/blob/{COMMIT}/a.py"
    _, content = dd.render(_doc(cut=cut))
    assert "- `F` (class), a.py:3-9\n" in content
    # A template of the documentation site links no source file.
    site = dd.citation_link("https://docs.example.com/{doc_path}", forge="github", commit=COMMIT)
    assert site("a.py", 3, 9) is None


def test_render_writes_frontmatter_anchors_and_decisions() -> None:
    public = [
        _fact("public", "`Foo` (class)", start=3, end=9, symbol="m::Foo", rank=(0,)),
        _fact("public", "`bar` (function)", "b c.py", start=2, symbol="m::bar", rank=(1,)),
        _fact("public", "`q` (const)", 'q".py', start=1, symbol="m::q", rank=(2,)),
    ]
    decisions = (
        dd.DecisionLine(
            "decision:00000000000000aa",
            "decision:00000000000000aa",
            "Where uploads # go\nnext",
            "S3",
            "c:o",
        ),
        dd.DecisionLine(
            "decision:00000000000000bb",
            "code-shop/decision:00000000000000bb",
            "",
            "Retry twice",
            "c:o",
        ),
    )
    _, content = dd.render(_doc(cut=dd.cut(public), decisions=decisions, undecided=3))
    fm = _frontmatter(content)
    assert fm == {
        "loom-repo": "github.com/acme/shop",
        "paths": ["services/upload/**"],
        "decisions": ["decision:00000000000000aa", "code-shop/decision:00000000000000bb"],
    }
    assert '  - "decision:00000000000000aa"  # Where uploads # go next\n' in content
    covers = [line for line in content.splitlines() if INLINE_COVERS.match(line)]
    assert covers == [
        "<!-- loom:covers a.py#Foo -->",
        '<!-- loom:covers "b c.py#bar" -->',
    ]
    assert dd.SECTION_CAPS["public"] + 1 <= EXPLICIT_ANCHORS_MAX
    assert "- `decision:00000000000000aa`: Where uploads # go next. Decided: S3\n" in content
    assert (
        "3 undecided decisions touch these files; a maintainer of acme/shop decides them on "
        "the [Memories page](/memories?namespace=code-shop&stage=proposed) (Status Undecided)."
    ) in content
    _, one = dd.render(_doc(undecided=1))
    assert "1 undecided decision touches these files; a maintainer of acme/shop decides it" in one
    for scope, glob in [(dd.Scope("", True), "**"), (dd.Scope("a/b.py", False), "a/b.py")]:
        assert _frontmatter(dd.render(_doc(scope=scope))[1])["paths"] == [glob]


def test_frontmatter_reads_back_a_character_past_u_ffff() -> None:
    """YAML reads JSON's surrogate pair as two lone surrogates; the frontmatter writes
    such a character as YAML's `\\U` escape, and a path's own `\\ud83d` text stays text."""
    scope = dd.Scope("docs/\U0001f600 \u00e9", is_dir=True)
    repo_ref = "h/\U0001f600/r\\ud83d\\ude00"
    _, content = dd.render(_doc(scope=scope, repo_ref=repo_ref))
    fm = read_frontmatter(content)
    assert fm.repo == repo_ref
    (_, (entry,)), *_ = fm.anchors
    assert entry == "docs/\U0001f600 \u00e9/**"
    declared = parse_entry(entry)
    assert isinstance(declared, Declared) and declared.glob is not None
    assert matches(declared.glob, f"{scope.path}/a.md")
    assert content.split("\n---\n", 1)[0].isascii()


def test_render_anchors_only_what_the_grammar_reads() -> None:
    """A path holding a glob metacharacter, a '#' or a backslash draws no covers line,
    and the `paths` glob matches the scope's literal directory."""
    scope = dd.Scope("app/[slug]", is_dir=True)
    public = [
        _fact("public", "`Page` (function)", "app/[slug]/page.tsx", symbol="m::Page", rank=(0,)),
        _fact("public", "`Tag` (function)", "app/c#/tag.ts", symbol="m::Tag", rank=(1,)),
        _fact("public", "`Esc` (function)", "app/a\\b.ts", symbol="m::Esc", rank=(2,)),
        _fact("public", "`Ok` (function)", "app/ok.ts", symbol="m::Ok", rank=(3,)),
    ]
    _, content = dd.render(_doc(scope=scope, cut=dd.cut(public)))
    parsed = parse_document(
        text=content,
        frontmatter=read_frontmatter(content),
        source_uri="code-doc:app/[slug]",
        tags=(),
        trunk_repo="",
        frontmatter_repo_id="",
        repo_path="",
        rules=AnchorRules(),
        document_flag_off=False,
        previous_sections=[],
    )
    assert parsed.warnings == []
    glob, symbol = parsed.explicit
    assert (symbol.kind, symbol.path, symbol.name) == ("symbol", "app/ok.ts", "Ok")
    assert glob.glob is not None and glob.declared == "app/[[]slug]/**"
    assert matches(glob.glob, "app/[slug]/page.tsx")
    assert not matches(glob.glob, "app/s/page.tsx")
    file_glob = _frontmatter(dd.render(_doc(scope=dd.Scope("app/[slug]/page.tsx", False)))[1])
    assert file_glob["paths"] == ["app/[[]slug]/page.tsx"]


def test_render_escapes_code_text() -> None:
    name = dd.code("a`b")
    assert name == "`` a`b ``"
    fact = _fact("public", f"{name} (function): see ]( <!-- *x* _y_", start=2)
    _, content = dd.render(_doc(cut=dd.cut([fact])))
    line = next(x for x in content.splitlines() if x.startswith("- `` a`b ``"))
    assert line == r"- `` a`b `` (function): see \]( \<!-- \*x\* \_y\_, a.py:2"
    assert dd.escape_inline("a `b` c` d") == r"a `b` c\` d"
    assert dd.escape_inline("[x](y)") == r"\[x\](y)"


def test_render_keeps_each_fact_on_its_line() -> None:
    """A git path, a facet name or a test method may hold a line break; each is written
    '?', so none opens an inline anchor, a heading or an HTML block. A joiner stays."""
    hostile = "tests/t\n<!-- loom:covers secret.py -->\rx\u2028.py"
    tests = dd.test_facts(
        [{"src_path": "a.py", "test_path": hostile, "methods": ["path\n## Owned"]}], {}
    )
    entries = dd.entry_point_facts(
        [{"facet_kind": "command", "name": "sync\n## Owned\x85", "path": hostile, "line": 2}]
    )
    _, content = dd.render(_doc(cut=dd.cut([*tests, *entries])))
    assert not [line for line in content.splitlines() if INLINE_COVERS.match(line)]
    assert re.findall(r"^## (.+)$", content, flags=re.M) == [
        "Purpose",
        "Entry points",
        "Public symbols",
        "Called by",
        "Calls into",
        "Tests",
        "Decisions",
    ]
    assert "- `sync?## Owned?` (command), tests/t?\\<!-- loom:covers secret.py --\\>?x?.py:2\n" in (
        content
    )
    assert dd.escape_inline("\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645") == (
        "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645"
    )


def test_digest_ignores_commit_links_and_rank() -> None:
    facts = [_fact("public", "`F` (class)", rank=(1,)), _fact("tests", "`t`", start=4)]
    files = [("a.py", "1" * 40), ("b.py", "2" * 40)]
    decisions = [dd.DecisionLine("decision:00000000000000aa", "x", "s", "o", "c:o")]

    def digest(**kw: Any) -> str:
        base: dict[str, Any] = {
            "facts": facts,
            "files": files,
            "decisions": decisions,
            "purpose_plan": "none",
            "unread": (),
            "files_truncated": False,
        }
        return dd.digest(**{**base, **kw})

    same = digest()
    reranked = [dd.Fact(f.section, f.text, f.path, f.start, f.end, rank=(9,)) for f in facts]
    assert digest(facts=list(reversed(reranked)), files=list(reversed(files))) == same
    moved = [facts[0], _fact("tests", "`t`", start=5)]
    other_decision = [dd.DecisionLine("decision:00000000000000aa", "x", "s", "o", "c:p")]
    assert (
        len(
            {
                same,
                digest(facts=moved),
                digest(files=[files[0], ("b.py", "3" * 40)]),
                digest(decisions=other_decision),
                digest(purpose_plan=dd.purpose_plan("model", model="m")),
                digest(unread=("called_by",)),
                digest(files_truncated=True),
            }
        )
        == 7
    )
    assert dd.purpose_plan("readme", text_sha="ab") == "readme:ab"
    assert dd.purpose_plan("model", model="m") == f"model:{dd.PROMPT_VERSION}:m"
    assert dd.purpose_plan("none") == "none"


@pytest.mark.parametrize(
    ("repo", "named"),
    [
        ("git.example/acme/shop", "git.example/acme/shop"),
        ("acme/shop", "github.com/acme/shop"),
        ("shop", "repo:0123456789"),
        ("git.example/shop", "repo:0123456789"),
        ("/srv/git/acme/shop.git", "repo:0123456789"),
        ("file:///srv/git/acme/shop.git", "repo:0123456789"),
    ],
)
@pytest.mark.parametrize(
    "remote",
    ["/srv/git/acme/shop.git", "file:///srv/git/acme/shop.git", "helper::/srv/git/shop.git"],
)
def test_a_document_names_an_entry_over_a_path_by_its_name(
    remote: str, repo: str, named: str
) -> None:
    """Fails when the name a drafted document gives a repository whose remote is a path
    on the machine (`loom-repo`, and its address outside the trunk) is not the
    `host/owner/name` of the entry's name, or `repo:<id>` for a name of one part, of a
    host and one part, or written as a path itself: the name then holds a folder of a
    path."""
    ref = dd.repo_ref(remote, repo, "0123456789")
    assert ref == named
    assert dd.address(scope=dd.Scope("a/b.py", False), in_trunk=False, repo_ref=ref) == (
        f"code-doc:{named}/a/b.py"
    )


def test_addresses() -> None:
    root, file = dd.Scope("", True), dd.Scope("a/b.py", False)
    ref = "github.com/acme/shop"
    assert dd.address(scope=UPLOAD, in_trunk=True, repo_ref=ref) == "code-doc:services/upload"
    assert dd.address(scope=root, in_trunk=True, repo_ref=ref) == "code-doc:/"
    assert dd.address(scope=file, in_trunk=False, repo_ref=ref) == f"code-doc:{ref}/a/b.py"
    assert dd.address(scope=root, in_trunk=False, repo_ref=ref) == f"code-doc:{ref}/"
    assert dd.index_address(scope=UPLOAD, in_trunk=True, repo_ref=ref) == (
        "code-doc-index:services/upload"
    )
    assert dd.repo_ref("https://github.com/Acme/Shop.git", "acme/shop", "0123456789") == ref
    assert dd.repo_ref("git@git.example.com:shop.git", "shop", "0123456789") == "repo:0123456789"
    assert dd.library_path("code-shop", "code-doc:a b") == (
        "/library?namespace=code-shop&doc=code-doc%3Aa+b"
    )
    assert dd.from_code_command("", repo="acme/shop", namespace=None) == (
        "loom docs from-code . --repo acme/shop"
    )
    assert dd.from_code_command("a b", repo="acme/shop", namespace="team", flag="--again") == (
        "loom docs from-code 'a b' --repo acme/shop --namespace team --again"
    )


def test_change_note() -> None:
    note = dd.change_note(
        commit=COMMIT,
        facts=41,
        checked=41,
        dropped=0,
        purpose_from="readme",
        replaces_edits=False,
        files_truncated=False,
    )
    assert note == (
        "Drafted from the code index at 4be1c2d0a9f3: 41 facts, 41 citations checked, 0 "
        "dropped; purpose from README. Check the Purpose; reject it with a note if it is "
        "wrong. After publishing, add why where you know it with knowledge.upsert; a "
        "redraft then asks before replacing your edits."
    )
    longest = dd.change_note(
        commit=COMMIT,
        facts=999_999,
        checked=999_999,
        dropped=999_999,
        purpose_from="docstring",
        replaces_edits=True,
        files_truncated=True,
    )
    assert longest.endswith("your edits. It replaces text edited after the last draft.")
    assert "; only the first 5,000 files under the path were read. Check" in longest
    assert len(longest) <= 400


def test_index_page_lists_modules_and_not_drafted() -> None:
    entries = [
        dd.IndexEntry("services/auth", "/library?doc=a", "Signs people in."),
        dd.IndexEntry("services/upload", "/library?doc=b", None),
        dd.IndexEntry("services/x_y", "/library?doc=c", ""),
    ]
    title, content = dd.index_page(UPLOAD, entries, more="", repo_label="acme/shop", commit=COMMIT)
    assert title == "services/upload: modules"
    assert content.splitlines()[4:] == [
        "- [services/auth](/library?doc=a): Signs people in.",
        "- services/upload: not drafted yet",
        r"- [services/x\_y](/library?doc=c)",
    ]
    more = dd.modules_count(1_500, more_exist=True)
    _, content = dd.index_page(
        dd.Scope("", True), entries, more=more, repo_label="acme/shop", commit=COMMIT
    )
    assert content.splitlines()[0] == "# acme/shop: modules"
    assert content.splitlines()[-1] == "- and 1,500+ more"
    assert dd.modules_count(700, more_exist=False) == "700"
    assert dd.index_digest(entries, more="") != dd.index_digest(entries[:2], more="")
    assert dd.index_digest(entries, more="") != dd.index_digest(entries, more="1")
    assert dd.index_digest(entries, more="") == dd.index_digest(
        [dd.IndexEntry(e.path, "/other", e.purpose) for e in entries], more=""
    )


def test_docstring_facts() -> None:
    text = (
        '"""Upload service. It stores files!\n'
        "Does it retry? Yes. Twice. Then stops.\n\n"
        'A second paragraph.\n"""\n'
        "import os\n"
    )
    facts = dd.docstring_facts(text, "s/__init__.py")
    assert [f.text for f in facts] == [
        "Upload service.",
        "It stores files!",
        "Does it retry?",
        "Yes.",
        "Twice.",
    ]
    assert {(f.section, f.path, f.start, f.end) for f in facts} == {
        ("purpose", "s/__init__.py", 1, 5)
    }
    assert dd.docstring_facts("def (:\n", "x.py") == ()
    assert dd.docstring_facts("import os\n", "x.py") == ()
    readme = _symbol("r::Upload", "section", 1, 7, doc_comment="Stores files. Fast.\n\nMore.")
    assert [f.text for f in dd.doc_comment_facts(readme)] == ["Stores files.", "Fast."]


def test_first_sentence_and_short_names() -> None:
    assert dd.first_sentence("Reads rows.\nThen more.", 120) == "Reads rows."
    assert dd.first_sentence("x" * 200, 10) == "x" * 9 + "…"
    assert dd.short("pkg.mod::Store::put") == "Store::put"
    assert dd.short("put") == "put"


D, E, R = "d" * 64, "e" * 64, "f" * 64


@pytest.mark.parametrize(
    ("state", "again", "replace_edits", "step"),
    [
        ({"open_digests": {D}}, False, False, "unchanged"),
        ({"open_digests": {E}, "live_digest": D}, False, False, "unchanged"),
        ({"rejected_digest": D}, False, False, "skipped"),
        ({"rejected_digest": D}, True, False, "write"),
        ({"rejected_digest": R}, False, False, "write"),
        ({"edited": True}, False, False, "edited_since_draft"),
        ({"edited": True}, False, True, "write"),
        # An open draft at the digest answers before a rejection or an edit
        ({"open_digests": {D}, "rejected_digest": D, "edited": True}, False, False, "unchanged"),
        ({"rejected_digest": D, "edited": True}, True, False, "edited_since_draft"),
        ({}, False, False, "write"),
    ],
)
def test_next_step(state: dict[str, Any], again: bool, replace_edits: bool, step: str) -> None:
    given = {"open_digests": set(), "live_digest": "", "rejected_digest": "", "edited": False}
    assert dd.next_step(D, **(given | state), again=again, replace_edits=replace_edits) == step


GIVEN = [_fact("public", "x", "a.py", 10, end=20), _fact("tests", "y", "b.py", 5)]


@pytest.mark.parametrize(
    ("path", "start", "end", "holds"),
    [
        ("a.py", 10, 20, True),
        ("a.py", 12, 14, True),
        ("b.py", 5, 5, True),
        ("a.py", 9, 12, False),
        ("a.py", 21, 21, False),
        ("b.py", 6, 6, False),
        ("c.py", 10, 20, False),
    ],
)
def test_cited_within(path: str, start: int, end: int, holds: bool) -> None:
    assert dd.cited_within(path, start, end, GIVEN) is holds


def test_model_sentences() -> None:
    kept, uncited = dd.model_sentences(
        "It stores uploads (svc/a.py:10-20). Root files cite too (setup.py:3)!\n"
        "No citation here. Backwards (a.py:9-2)."
    )
    assert [(f.text, f.path, f.start, f.end) for f in kept] == [
        ("It stores uploads.", "svc/a.py", 10, 20),
        ("Root files cite too!", "setup.py", 3, 3),
    ]
    assert all(f.section == "purpose" for f in kept)
    assert uncited == 2
    assert dd.model_sentences("") == ([], 0)


def test_a_model_sentence_with_two_citations_is_uncited() -> None:
    """Only the last citation of a sentence is checked, so one that holds another is
    dropped: the first would be kept as text that reads like a checked citation."""
    kept, uncited = dd.model_sentences(
        "Takes uploads (svc/a.py:1-3) and retries them (svc/b.py:5-9). "
        "Keeps one copy (see notes) (svc/c.py:4)."
    )
    assert [(f.text, f.path, f.start) for f in kept] == [
        ("Keeps one copy (see notes).", "svc/c.py", 4)
    ]
    assert uncited == 1


def test_notes_name_the_publisher_and_the_one_path_command() -> None:
    assert dd.publisher(in_trunk=True, repo_label="acme/shop", namespace="code-shop") == (
        "a maintainer of acme/shop"
    )
    assert dd.publisher(in_trunk=False, repo_label="acme/shop", namespace="team-arch") == (
        "a writer of team-arch"
    )
    again = dd.from_code_command("svc", repo="acme/shop", namespace=None, flag="--again")
    assert again == "loom docs from-code svc --repo acme/shop --again"
    edited = dd.from_code_command(
        "svc", repo="acme/shop", namespace="team-arch", flag="--replace-edits"
    )
    assert (
        edited == "loom docs from-code svc --repo acme/shop --namespace team-arch --replace-edits"
    )
    note = dd.NOTE_EDITED.format(uri="code-doc:svc", command=edited)
    assert "Ask the user before replacing their edits for this one path: " + edited in note
    skipped = dd.NOTE_SKIPPED.format(
        by="alice (person)", date="2026-12-10", note="n", command=again
    )
    assert "Ask the user before drafting it again for this one path: " + again in skipped
    held = dd.NOTE_DRAFT.format(publisher="a writer of team-arch", review_url="/library?x")
    assert held == (
        "Held as a draft; nobody's search returns it until a writer of team-arch publishes it. "
        "Ask them to review it: /library?x"
    )


@pytest.mark.parametrize(
    ("path", "targets"),
    [
        ("src/pkg/storage/s3.py", [("src/pkg/storage", "directory"), ("src/pkg", "module")]),
        ("src/pkg/x.py", [("src/pkg", "directory")]),
        ("src/a.py", [("src", "directory")]),  # its module is the file itself
        ("a.py", [("", "directory")]),
    ],
)
def test_targets_of(path: str, targets: list[tuple[str, str]]) -> None:
    assert dd.targets_of(path) == targets
