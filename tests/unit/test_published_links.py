"""Absolute links that published files carry (registry listing, plugin manifests, package
metadata and READMEs, the citation, the chart, the issue templates) resolve to files, folders
and site headings in this repository; the doc-link check follows only relative links. The
Claude Code plugin's README, which a plugin directory serves alone, is also held to the
size a listing's preview renders and to tables whose rows have their header's cells."""

from __future__ import annotations

import json
import re
from pathlib import Path

from tests.unit._docs_tables import cells
from tests.unit.markdown_links import FENCE, HEADING, site_ids

ROOT = Path(__file__).resolve().parents[2]
CLAUDE = ROOT / "integrations" / "claude-code-plugin"
CODEX = ROOT / "integrations" / "codex-plugin"

SITE = "https://loom.clickhouse.com/docs/"
# The largest README a plugin directory renders in a listing's preview, in bytes.
README_PREVIEW_BYTES = 262_144


def _site_anchors(page: Path) -> set[str]:
    """The heading ids the docs site gives a page."""
    headings = HEADING.finditer(FENCE.sub("", page.read_text()))
    return set(site_ids([(len(h[0]) - len(h[0].lstrip("#")), h[1]) for h in headings])) - {None}


def _site_page(url: str) -> Path:
    """The docs/ source of a documentation-site URL: `<site>/a/b/` is `docs/a/b.md`, or
    `docs/a/b/index.md` for a section's index page."""
    path = url.removeprefix(SITE).partition("#")[0].strip("/")
    page = ROOT / "docs" / f"{path}.md"
    return page if path and page.is_file() else ROOT / "docs" / path / "index.md"


def test_both_plugins_link_the_data_handling_section() -> None:
    """The privacy link of both listings is an absolute URL, which the doc-link check does
    not follow; renaming the section would leave both listings pointing at nothing."""
    claude = json.loads((CLAUDE / ".claude-plugin" / "plugin.json").read_text())
    codex = json.loads((CODEX / ".codex-plugin" / "plugin.json").read_text())
    url = claude["privacyPolicyUrl"]
    assert url == codex["interface"]["privacyPolicyURL"]
    assert url.startswith(SITE) and url.endswith("#data-handling")
    assert "\n## Data handling\n" in _site_page(url).read_text()


def test_published_links_resolve() -> None:
    """The registry listing, the plugin manifests, both pyproject files, the SDK packages
    and their READMEs, the Claude Code plugin's README, the citation, the chart and the
    issue templates publish absolute repository and site links, which the doc-link check
    does not follow; a renamed file, folder or heading breaks them."""
    text = "\n".join(
        (ROOT / f).read_text()
        for f in (
            "server.json",
            ".claude-plugin/plugin.json",
            ".cursor-plugin/plugin.json",
            "plugin.json",
            "integrations/claude-code-plugin/.claude-plugin/plugin.json",
            "integrations/codex-plugin/.codex-plugin/plugin.json",
            "pyproject.toml",
            "sdk/python/pyproject.toml",
            "sdk/typescript/package.json",
            "CITATION.cff",
            "deploy/helm/loom/Chart.yaml",
            ".github/ISSUE_TEMPLATE/config.yml",
            ".github/ISSUE_TEMPLATE/10_question.yaml",
            ".github/ISSUE_TEMPLATE/80_documentation-issue.yaml",
            "sdk/python/README.md",
            "sdk/typescript/README.md",
            # A plugin directory serves this README without the rest of the repository.
            "integrations/claude-code-plugin/README.md",
            "integrations/codex-plugin/README.md",
        )
    )
    links = re.findall(
        r"https://(?:github\.com/ClickHouse/loom/blob/main|raw\.githubusercontent\.com/ClickHouse/loom/main)/([^\"#\s)]+)",
        text,
    )
    folders = re.findall(r"https://github\.com/ClickHouse/loom/tree/main/([^\"#\s)]+)", text)
    site_links = re.findall(re.escape(SITE) + r"[^\"\s)]*", text)
    assert links and site_links
    for path in links:
        assert (ROOT / path).is_file(), path
    for path in folders:
        assert (ROOT / path).is_dir(), path
    for url in site_links:
        page = _site_page(url)
        assert page.is_file(), url
        anchor = url.partition("#")[2]
        assert not anchor or anchor in _site_anchors(page), url


def test_plugin_readme_and_docs_page_name_the_same_local_commands() -> None:
    """The plugin README, which a plugin directory serves alone, and the hooks page carry
    the same paragraph on what the hooks run locally; a change to one must reach both."""

    def paragraph(text: str) -> str:
        start = text.index("The plugin's hooks and its MCP header helper ")
        return " ".join(text[start : text.index("\n\n", start)].split())

    readme = (CLAUDE / "README.md").read_text()
    page = (ROOT / "docs/features/integrations/claude-code.md").read_text()
    assert paragraph(readme) == paragraph(page)


def test_the_plugin_readme_fits_the_listing_preview() -> None:
    """The plugin README is no larger than a plugin directory renders in a listing's
    preview: the directory's validator (its command is in the `integrations/` row of
    `loom-pre-push`) reports a larger one as not rendered, and the listing then shows no
    README. The tables under "What it wires" and "Environment" are written compact, one
    space around each cell, between the formatter's range markers; padded to their widest
    cell they alone take the file past the bound."""
    size = len((CLAUDE / "README.md").read_bytes())
    assert size <= README_PREVIEW_BYTES, f"README.md is {size} bytes"


def test_every_row_of_the_plugin_readme_tables_has_its_headers_cells() -> None:
    """Every row of a table in the plugin README has as many cells as the table's header.
    Where a table is rendered, the cells a row has past its header's count are dropped, so
    the text after a stray `|` is not shown; a `|` inside a cell is written `\\|`, in a
    code span too."""
    uneven: list[tuple[str, int, int]] = []
    header: list[str] = []
    tables = 0
    for line in FENCE.sub("", (CLAUDE / "README.md").read_text()).splitlines():
        if not line.startswith("|"):
            header = []
            continue
        row = cells(line)
        if not header:
            header, tables = row, tables + 1
        elif len(row) != len(header):
            uneven.append((" | ".join(row[:2])[:80], len(row), len(header)))
    assert tables, "the plugin README no longer has a table"
    assert uneven == [], f"rows whose cells are not their header's: {uneven}"
