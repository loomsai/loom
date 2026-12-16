"""Links and heading anchors of a Markdown page, as GitHub and the docs site render them."""

from __future__ import annotations

import re
from pathlib import Path

from markdown_it import MarkdownIt

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$", re.MULTILINE)
_COMMONMARK = MarkdownIt("commonmark")


def slug(heading: str) -> str:
    text = re.sub(r"<[^>]+>", "", heading).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    out = set()
    for h in HEADING.findall(FENCE.sub("", path.read_text())):
        base = slug(h)
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.add(base if n == 0 else f"{base}-{n}")
    return out


def links(path: Path) -> list[str]:
    return LINK.findall(FENCE.sub("", path.read_text()))


def rendered(heading: str) -> str:
    """A heading's text as the docs site renders it: the text of its inline CommonMark."""
    tokens = _COMMONMARK.parseInline(heading)[0].children or []
    return "".join(t.content for t in tokens if t.type in ("text", "code_inline")).strip()


def site_ids(headings: list[tuple[int, str]]) -> list[str | None]:
    """The ids the docs site gives a page's headings, each given in page order as its level
    and Markdown text. The page title, a first level-one heading, gets none: Blume's codemod
    (`takeH1`, run by docs/scripts/prepare-content.mjs) lifts a page's leading H1 into its
    frontmatter. The page's first run of numbered level-two headings are steps, each id'd
    from its Markdown (`procedureHeadingId` in docs/scripts/prepare-content.mjs). Any other
    heading gets github-slugger's id of its rendered text, a repeat numbered."""
    ids: list[str | None] = []
    seen: dict[str, int] = {}
    steps = "before"
    for i, (level, text) in enumerate(headings):
        if i == 0 and level == 1:
            ids.append(None)
            continue
        step = re.fullmatch(r"(\d+)\. (.+)", text) if level == 2 else None
        if level == 2:
            if steps == "before" and step:
                steps = "in"
            elif steps == "in" and not step:
                steps = "after"
        if step and steps == "in":
            words = re.sub(r"[^\w\s-]|_", "", f"{step[1]}-{step[2]}".lower()).strip()
            ids.append(re.sub(r"\s+", "-", words))
            continue
        base = site = re.sub(r"[^\w\- ]", "", rendered(text).lower()).replace(" ", "-")
        while site in seen:
            seen[base] += 1
            site = f"{base}-{seen[base]}"
        seen[site] = 0
        ids.append(site)
    return ids
