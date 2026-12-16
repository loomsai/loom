"""The decisions block as GitHub renders it: the HTML GitHub's Markdown API returned for
one block (`fixtures/pr_block/github_rendered.html`, sent as
`fixtures/pr_block/github_block.md` in `gfm` mode with a repository as context) shows
every field word for word, links, references and mentions nothing, and draws no math or
emoji. CH-free.

A change to the block's format fails the first assertion: render the block again, send it
with `gh api -X POST /markdown -f mode=gfm -f context=<owner>/<repo> -F text=@github_block.md`,
check the reply by hand and replace both files."""

from __future__ import annotations

import html
import re
from pathlib import Path

from server.memory.domain import pr_block as pb

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pr_block"
CODE_LIKE = pb.BlockEntry(
    key="decision:0123456789abcdef",
    stage="decided",
    outcome="Return Result<T, E>; never emit <!-- comments --> or :warning: for $(CC) $(LD)",
    scenario="Errors from the loader's __init__.py | the [public] API",
    reasoning="A panic in __init__.py ends the process </details> and *every* caller loses `state`.",
    alternatives=(
        "Raise ~~an exception~~ & log it, 1. first",
        "# Retry -- then give up -->",
        "Quote $$body$$ with a :lock: tag, not tenant:id:shard",
    ),
)
REFERENCES = pb.BlockEntry(
    key="decision:fedcba9876543210",
    stage="proposed",
    outcome="fixes #12 @alice GH-12 acme/shop#3 https://x www.example.com",
    scenario="closes acme/shop#12 and resolves #7 for @bob",
    reasoning="See https://github.com/acme/shop/issues/12 and gh-4; fixes #12.",
    alternatives=(),
    success=True,
    realized_outcome="Worked for @alice in #12",
)


def _text(fragment: str) -> str:
    """What a reader sees of an HTML fragment, zero-width spaces aside."""
    return html.unescape(re.sub(r"<[^>]+>", "", fragment)).replace(pb.ZWSP, "")


def test_github_rendering_fixture() -> None:
    runs = ["cc-1", "mcp_2", ":id:7", "x:id:y"]
    rendered = pb.render([CODE_LIKE, REFERENCES], (), more=0, private=0, run_ids=runs)
    assert rendered.text + "\n" == (FIXTURES / "github_block.md").read_text(encoding="utf-8")
    page = (FIXTURES / "github_rendered.html").read_text(encoding="utf-8")
    assert "<a " not in page, "GitHub linked a reference, mention or URL"
    assert "<math-renderer" not in page, "GitHub rendered math"
    assert '<h3 dir="auto">Decisions behind this change</h3>' in page
    summaries = [_text(s) for s in re.findall(r"<summary>(.*?)</summary>", page)]
    assert summaries == [
        f"Decision: {CODE_LIKE.outcome}",
        f"Decision (proposed): {REFERENCES.outcome}",
    ]
    paragraphs = [
        [_text(line) for line in p.split("<br>\n")]
        for p in re.findall(r"<p dir=\"auto\">(.*?)</p>", page, re.S)
    ]
    assert paragraphs == [
        [
            f"Context: {CODE_LIKE.scenario}",
            f"Why: {CODE_LIKE.reasoning}",
            *(f"Rejected: {alt}" for alt in CODE_LIKE.alternatives),
            f"Loom key: {CODE_LIKE.key}",
        ],
        [
            f"Context: {REFERENCES.scenario}",
            f"Why: {REFERENCES.reasoning}",
            f"Outcome: Worked: {REFERENCES.realized_outcome}",
            f"Loom key: {REFERENCES.key}",
        ],
        [f"Recorded with ClickHouse Loom: runs {', '.join(runs)}."],
    ]
    assert "loom:decisions" not in page and "Loom-Run" not in page
