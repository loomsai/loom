"""`md_links`: which Markdown links of a document name a Loom document, where they point,
and the section and line each sits on. CH-free."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain.index.repo_documents import address
from server.knowledge.domain.md_links import (
    LINKS_MAX,
    RAW_CHARS_MAX,
    DocLink,
    TextLinks,
    links,
    target,
)
from server.knowledge.domain.sections import DOCUMENT_KEY, DocSection, keyed
from server.knowledge.domain.text_owner import TextOwnerKind
from tests.unit.code_fixtures import grows_linearly

REPO = "0123456789"


def _sections(text: str) -> list[DocSection]:
    return keyed("guide/intro.md", text, [])


def _text_links(text: str, **kw: Any) -> TextLinks:
    args: dict[str, Any] = {"source_uri": "guide/intro.md", "owner": "loom"}
    return links(text, _sections(text), **{**args, **kw})


def _links(text: str, **kw: Any) -> list[DocLink]:
    return _text_links(text, **kw).found


def _raws(text: str, **kw: Any) -> list[str]:
    return [link.raw for link in _links(text, **kw)]


def _target(raw: str, owner: TextOwnerKind = "loom", **kw: Any) -> Any:
    return target(raw, owner=owner, **{"source_uri": "guide/intro.md", **kw})


def test_inline_and_reference_links_are_found_with_line_and_section() -> None:
    text = (
        "See [setup](setup.md) first.\n"
        "# Install\n"
        'Then [run](run.md "Running") and [the [nested] one](<deep/a b.md>).\n'
        "[ref]: ref.md\n"
    )
    found = _links(text)
    by_key = {s.path: s.key for s in _sections(text)}
    install = by_key[("Install",)]
    assert [(link.raw, link.line, link.section_key) for link in found] == [
        ("setup.md", 1, by_key.get((), DOCUMENT_KEY)),
        ("run.md", 3, install),
        ("deep/a b.md", 3, install),
        ("ref.md", 4, install),
    ]


@pytest.mark.parametrize("preamble", ["Intro\n", ""])
def test_a_link_on_a_heading_line_belongs_to_the_section_above(preamble: str) -> None:
    """A section starts at its body, after its heading line: a link in the first heading
    is the preamble's, or the document's when there is none."""
    text = f"{preamble}# See [x](x.md)\nbody [y](y.md)\n"
    by_key = {s.path: s.key for s in _sections(text)}
    assert [(link.raw, link.section_key) for link in _links(text)] == [
        ("x.md", by_key.get((), DOCUMENT_KEY)),
        ("y.md", by_key[("See [x](x.md)",)]),
    ]


def test_a_reference_destination_opened_by_an_angle_bracket_must_close_it() -> None:
    """A destination `<docs/x.md` with no `>` defines no link (CommonMark): it is never
    recorded under the path with its last character cut."""
    text = "[a]: <docs/x.md\n[b]: <docs/y.md>\n[c]: docs/z.md\n"
    assert _raws(text) == ["docs/y.md", "docs/z.md"]


def test_images_autolinks_and_footnotes_are_not_links() -> None:
    text = "![logo](logo.md) <guide/a.md> [^1] and [^1]: note.md\n[^2]: other.md\n"
    assert _raws(text) == []


def test_links_in_fences_html_blocks_code_spans_and_comments_are_ignored() -> None:
    text = (
        "```\n[a](fenced.md)\n```\n"
        "<div>\n[b](html.md)\n</div>\n\n"
        "Inline `[c](span.md)` and <!-- [d](comment.md) --> but [e](kept.md).\n"
    )
    assert _raws(text) == ["kept.md"]


def test_a_code_span_closes_on_a_run_of_its_own_length_and_unclosed_markup_is_text() -> None:
    text = "``[a](span.md)`` `x``[b](in.md)` [c](kept.md) ``` [d](lone.md) <!--[e](open.md)\n"
    assert _raws(text) == ["kept.md", "lone.md", "open.md"]


@pytest.mark.parametrize("unit", ["`", "x``", "<!--", "<!-- `"])
def test_a_line_of_backtick_runs_and_comment_openers_costs_linear_time(unit: str) -> None:
    def run(n: int) -> None:
        links("x" + unit * n, [], source_uri="guide/intro.md", owner="loom")

    grows_linearly(run, 50_000, 200_000)


def test_a_link_on_the_line_that_opens_an_html_block_is_ignored() -> None:
    text = (
        "<!-- old: [guide](old.md)\nstill old\n-->\n\n"
        "<details><summary>See [setup](setup.md)</summary>\n\n"
        "<h2>Also [x](heading.md)</h2>\n\n"
        "<!-- [d](comment.md) --> [e](after-comment.md)\n\n"
        "[kept](kept.md)\n"
    )
    assert _raws(text) == ["kept.md"]


def test_frontmatter_is_not_scanned_but_counts_in_line_numbers() -> None:
    text = "---\nsee: '[x](front.md)'\n---\n[y](body.md)\n"
    assert [(link.raw, link.line) for link in _links(text)] == [("body.md", 4)]


def test_external_schemes_in_page_anchors_and_protocol_relative_targets_are_skipped() -> None:
    text = (
        "[a](https://example.com/x.md) [b](mailto:a@example.com) [c](#install)"
        " [d](//cdn.example.com/x.md) [e](a.md)\n"
    )
    assert _raws(text) == ["a.md"]


def test_knowledge_links_name_their_namespace_even_the_pages_own() -> None:
    assert _target("knowledge:team/guide/a.md") == ("team", "guide/a.md", "")
    # The page's own namespace is named too: a move to another namespace keeps the target.
    assert _target("knowledge:docs/guide/a%20b.md#part") == ("docs", "guide/a b.md", "")
    # A synced page's knowledge: link is followed like any page's.
    assert _target("knowledge:team/x.md", owner="source") == ("team", "x.md", "")


def test_a_malformed_knowledge_link_keeps_an_empty_uri() -> None:
    assert _target("knowledge:team") == ("team", "", "")


def test_repository_links_resolve_from_the_file_and_from_the_root() -> None:
    repo = {"owner": "repository", "repo": REPO, "repo_path": "docs/guide/intro.md"}
    assert _target("setup.md", **repo) == ("", address(REPO, "docs/guide/setup.md"), "")
    assert _target("../api/README.MD", **repo) == ("", address(REPO, "docs/api/README.MD"), "")
    assert _target("/CONTRIBUTING.md", **repo) == ("", address(REPO, "CONTRIBUTING.md"), "")


def test_repository_links_to_non_markdown_files_are_not_followed() -> None:
    repo = {"owner": "repository", "repo": REPO, "repo_path": "docs/intro.md"}
    assert _target("../server/main.py", **repo) is None
    assert _target("diagram.png", **repo) is None


def test_a_repository_link_above_the_root_never_exists() -> None:
    repo = {"owner": "repository", "repo": REPO, "repo_path": "docs/intro.md"}
    _, uri, _ = _target("../../outside.md", **repo)
    assert uri == address(REPO, "../outside.md")


def test_loom_page_links_carry_the_relative_and_the_literal_address() -> None:
    assert _target("setup.md") == ("", "guide/setup.md", "setup.md")
    assert _target("../top.md") == ("", "top.md", "../top.md")
    # A rooted path is from the namespace's root, and holds there alone.
    assert _target("/guide/setup.md") == ("", "guide/setup.md", "")
    # A page at the root resolves to the path as written: one address.
    assert _target("setup.md", source_uri="intro.md") == ("", "setup.md", "")


def test_a_page_with_a_url_address_resolves_against_its_folder() -> None:
    wiki = "https://wiki.example.com/team/intro?rev=2"
    assert _target("setup", source_uri=wiki) == ("", "https://wiki.example.com/team/setup", "setup")
    # Any scheme with a host, not only those urllib joins: the host is kept as written.
    assert _target("b.md", source_uri="doc://story/a.md") == ("", "doc://story/b.md", "b.md")
    assert _target("../b.md", source_uri="doc://story/ch1/a.md") == (
        "",
        "doc://story/b.md",
        "../b.md",
    )
    assert _target("b.md", source_uri="kb://wiki") == ("", "kb://wiki/b.md", "b.md")
    # A scheme without a host is a folder like any other.
    assert _target("b.md", source_uri="notes:2026/a.md") == ("", "notes:2026/b.md", "b.md")


def test_synced_pages_and_files_follow_only_knowledge_links() -> None:
    for owner in ("source", "file"):
        assert _raws("[a](setup.md) [b](knowledge:team/x.md)\n", owner=owner) == [
            "knowledge:team/x.md"
        ]


def test_query_fragment_and_percent_encoding_are_handled() -> None:
    assert _target("setup%20guide.md?plain=1#install") == (
        "",
        "guide/setup guide.md",
        "setup guide.md",
    )
    assert _target("?plain=1") is None


def test_links_inside_hidden_spans_are_left_out() -> None:
    """Fails when a link in a passage the original hid is kept, or a hidden range moves
    the line or section of a visible link after it."""
    text = "# Guide\n\nA [gone](gone.md) and [kept](kept.md).\n[gone2](gone2.md)\n"
    text += "[next](next.md)\n"
    start = text.index("[gone]")
    second = text.index("[gone2]")
    hidden = [(start, text.index(" and")), (second, text.index("\n", second))]
    found = _links(text, hidden=hidden)
    assert [(link.raw, link.line) for link in found] == [("kept.md", 3), ("next.md", 5)]
    assert {link.section_key for link in found} == {_sections(text)[0].key}


def test_the_first_500_links_are_kept_and_a_text_with_more_says_so() -> None:
    lines = [f"[l{i}](page-{i}.md)\n" for i in range(LINKS_MAX + 20)]
    kept = _text_links("".join(lines))
    assert len(kept.found) == LINKS_MAX and kept.found[-1].raw == f"page-{LINKS_MAX - 1}.md"
    assert kept.cut
    # an external link past the 500th is not one the check would follow
    assert not _text_links("".join(lines[:LINKS_MAX]) + "[x](https://example.com)\n").cut


def test_a_long_target_is_cut_where_it_is_stored() -> None:
    long = "a" * (RAW_CHARS_MAX + 10) + ".md"
    (link,) = _links(f"[x]({long})\n")
    assert len(link.raw) == RAW_CHARS_MAX and len(link.target_uri) == RAW_CHARS_MAX
