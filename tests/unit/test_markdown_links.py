"""The Markdown page helper: links outside fences, GitHub anchors and docs-site ids."""

from __future__ import annotations

from pathlib import Path

from tests.unit.markdown_links import anchors, links, site_ids

PAGE = """# Install

## Install

## The <code>loom</code> CLI

[guide](./guide.md) and ![logo](./logo.png) and [titled](./t.md "Title")

```sh
[not a link](./fenced.md)
```
"""


def test_a_repeated_heading_gets_a_numbered_anchor_and_html_is_dropped(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(PAGE)
    assert anchors(page) == {"install", "install-1", "the-loom-cli"}


def test_links_skip_images_and_fenced_code(tmp_path: Path) -> None:
    page = tmp_path / "page.md"
    page.write_text(PAGE)
    assert links(page) == ["./guide.md", "./t.md"]


def test_site_ids_are_the_docs_site_ids() -> None:
    # The expected ids are github-slugger's and `procedureHeadingId`'s output for these
    # headings: a step drops the underscore that github-slugger keeps, and the site renders
    # a link as its label, an autolink as its URL, emphasis without its markers, an entity
    # decoded and an escaped character as itself before github-slugger slugs the text.
    headings = [
        (1, "Guide"),
        (2, "1. Set `max_rows`"),
        (2, "2. Run it"),
        (2, "The write → derive loop"),
        (3, "Café & `Option<T>`"),
        (2, "A"),
        (2, "A"),
        (2, "A-1"),
        (2, "3. Set `max_rows`"),
        (2, "See [the roles](roles.md)"),
        (2, "The _quick_ path"),
        (2, "A &amp; B"),
        (2, "See <https://example.com>"),
        (2, "Option\\<T\\>"),
        (2, "The \\_quick\\_ path"),
        (2, "Write to <support@example.com>"),
    ]
    assert site_ids(headings) == [
        None,
        "1-set-maxrows",
        "2-run-it",
        "the-write--derive-loop",
        "café--optiont",
        "a",
        "a-1",
        "a-1-1",
        "3-set-max_rows",
        "see-the-roles",
        "the-quick-path",
        "a--b",
        "see-httpsexamplecom",
        "optiont",
        "the-_quick_-path",
        "write-to-supportexamplecom",
    ]
