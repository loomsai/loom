"""code/domain/pr_lexemes.py — the PR text the history leg scores
: template boilerplate stripped, linked issues parsed, the
row builder writes every persisted column."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.clients.github import MergedPR
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.index.conventions_rules import category_of
from server.code.domain.pr_lexemes import (
    linked_issues,
    pr_lexemes,
    strip_for_read_back,
    strip_pr_template,
)
from server.code.store.index import CODE_PR_COLS
from server.code.store.index.rows import pr_history_row
from server.code.workers.pr_history import pr_rows
from server.memory.domain import pr_block

_BODY = """Closes: https://github.com/ClickHouse/ClickHouse/issues/116268
Fixes #118729 and resolves: #118729 (dup). Related: #114783

`system.asynchronous_insert_log.query` reported the unmasked query text.
One branch reused the queue's batching key instead of calling `serializeQuery`.

### Changelog category (leave one):
- Bug Fix (user-visible misbehavior in an official stable release)

### Changelog entry (a [user-readable short description](https://github.com/x/y) of the changes):
Fixed cleartext credentials in `system.asynchronous_insert_log.query`.

### Modify your CI run
- [ ] Allow: Integration Tests
- [x] Exclude: Stateless tests

<!-- CI automatic block start :ci_links: -->
---
Workflow [[PR](https://s3.amazonaws.com/clickhouse-test-reports/praktika.html?PR=1)]
Sync PR [[sync-upstream/pr/1](https://github.com/search?q=1)]
<!-- CI automatic block end -->
Improvement of the masking also covers `system.processes`.
"""


def test_linked_issues_accepts_hash_and_url_forms_and_dedupes() -> None:
    assert linked_issues(_BODY) == [116268, 118729]
    # "Related:" is not a closing keyword; a bare #N without one is not linked
    assert linked_issues("Related: #5\nsee #6") == []
    assert linked_issues("fix:#7 CLOSES #8 Resolved #9") == [7, 8, 9]
    assert linked_issues("") == []


def test_strip_pr_template_keeps_prose_and_drops_boilerplate() -> None:
    kept = strip_pr_template(_BODY)
    assert "batching key" in kept and "serializeQuery" in kept
    assert "Fixed cleartext credentials" in kept
    # prose beginning with a category word survives; the category bullet does not
    assert "Improvement of the masking" in kept
    assert "Bug Fix (user-visible" not in kept
    for gone in (
        "Changelog category",
        "Changelog entry",
        "Modify your CI run",
        "Allow: Integration",
        "Exclude: Stateless",
        "Workflow [[PR",
        "Sync PR",
        "https://",
        "ci_links",
    ):
        assert gone not in kept, gone


def test_pr_lexemes_uses_the_chunk_tokenizer_and_folds_issue_titles() -> None:
    lex = pr_lexemes(
        "Mask secrets in `system.asynchronous_insert_log.query`",
        _BODY,
        issue_titles=["Credentials leak via async insert log"],
    )
    toks = lex.split(" ")
    assert toks == code_tokens(
        "\n".join(
            [
                "Mask secrets in `system.asynchronous_insert_log.query`",
                strip_pr_template(_BODY),
                "Credentials leak via async insert log",
            ]
        )
    )
    assert "asynchronous_insert_log" in toks and "asynchronous" in toks
    assert "credentials" in toks and "leak" in toks
    assert "changelog" not in toks and "https" not in toks
    # deterministic + idempotent: the same input stores the same string
    assert lex == pr_lexemes(
        "Mask secrets in `system.asynchronous_insert_log.query`",
        _BODY,
        issue_titles=["Credentials leak via async insert log"],
    )


def test_pr_history_row_writes_every_persisted_column() -> None:
    row = pr_history_row(
        org="o",
        namespace="code-x",
        pr_number=7,
        title="Fix crash in Foo::bar",
        body_excerpt=_BODY,
        author="alice",
        files=["src/Foo.cpp", "src/Foo.h"],
        merged_at=datetime(2026, 9, 1, tzinfo=UTC),
        linked=[116268],
    )
    assert set(row) == set(CODE_PR_COLS)
    assert row["linked_issues"] == [116268]  # the fetch path's full-body parse wins
    assert "foo" in row["lexemes"].split(" ") and "crash" in row["lexemes"].split(" ")
    assert row["version"] > 0 and row["files"] == ["src/Foo.cpp", "src/Foo.h"]
    # without an explicit list the numbers come from the stored excerpt
    assert pr_history_row(
        org="o",
        namespace="n",
        pr_number=1,
        title="t",
        body_excerpt=_BODY,
        author="a",
        files=["src/a.cpp"],
        merged_at=datetime(2026, 9, 1, tzinfo=UTC),
    )["linked_issues"] == [116268, 118729]


@pytest.mark.parametrize(
    ("body", "kept"),
    [
        ("a<!--x-->b<!--y-->c", "a b c"),
        ("a<!---->b", "a b"),
        ("a<!-->b-->c", "a b-->c"),
        ("a<!--->b-->c", "a b-->c"),
        ("a<!--x--!>b-->c", "a b-->c"),
        ("a<!--x--!-y-->b", "a b"),
        ("a<!---b", "a<!---b"),
        ("a<!--x-->b<!--open", "a b<!--open"),
    ],
)
def test_html_comments_are_dropped_where_html_ends_them(body: str, kept: str) -> None:
    """`<!-->` and `<!--->` end at once and `--!>` ends a comment as `-->` does: GitHub
    shows the text after them."""
    assert strip_pr_template(body) == kept


def test_a_description_keeps_the_lines_after_a_bang_close() -> None:
    body = "Intro\n<!-- note --!>\nThe retry loop backs off.\n<!-- template -->\n"
    assert strip_pr_template(body) == "Intro\nThe retry loop backs off."


def test_read_back_keeps_the_text_after_a_bang_close() -> None:
    body = "Intro\n<!-- note --!>\nThe retry loop backs off.\n<!-- template -->\n"
    assert strip_for_read_back("Retry", body) == "Retry\n\nIntro\n \nThe retry loop backs off."


def test_the_linked_issue_pattern_reads_what_the_greedy_runs_did() -> None:
    assert linked_issues("fix:#1 fix : #2 fix  #3 fixes https://github.com/a/b/issues/4") == [
        1,
        2,
        3,
        4,
    ]


def _decisions_block(outcome: str) -> str:
    entry = pr_block.BlockEntry(
        key="decision:00000000000000aa",
        stage="decided",
        outcome=outcome,
        scenario="- Bug Fix",
        reasoning="Fixes #12 for @alice.",
        alternatives=("- New Feature",),
    )
    return pr_block.render([entry], (), more=0, private=0, run_ids=["cc-1"]).text


class _Titles:
    async def gh_item_titles(self, _org: str, _ns: str, numbers: list[int]) -> dict[int, str]:
        return {n: f"Issue {n}" for n in numbers}


async def _row(body: str) -> dict[str, Any]:
    at = datetime(2026, 9, 1, tzinfo=UTC)
    pr = MergedPR(
        number=7, title="t", author="a", labels=[], merge_commit_sha="", merged_at=at,
        updated_at=at, body=body,
    )  # fmt: skip
    (row,) = await pr_rows(_Titles(), "o", "code-x", [pr])
    return row


async def test_category_ignores_the_block() -> None:
    """AC 9: the stored excerpt, which the changelog category reads, holds no block, not
    even a category bullet typed into it."""
    block = _decisions_block("Improvement of nothing")
    typed = block.replace("**Loom key:**", "- New Feature\n**Loom key:**")
    row = await _row(f"- Improvement\n\n{typed}\n")
    assert "loom:decisions" not in row["body_excerpt"] and "Context" not in row["body_excerpt"]
    assert category_of([], row["body_excerpt"]) == ("improvement", "changelog_bullet")
    bare = await _row(f"Keeps the cache warm.\r\n\r\n{typed}\r\n")
    assert bare["body_excerpt"] == "Keeps the cache warm.\r\n\r\n\r\n"
    assert category_of([], bare["body_excerpt"]) == ("", "")


async def test_linked_issues_ignore_the_block() -> None:
    """AC 8: a closing reference inside the block, even one a person typed into it, links
    no issue, and the block adds no lexeme."""
    block = _decisions_block("Close the export bug, fixes #12")
    typed = block.replace("**Loom key:**", "fixes #13\n**Loom key:**")
    row = await _row(f"fixes #3\n\n{typed}\n")
    assert row["linked_issues"] == [3]
    assert row["lexemes"] == pr_lexemes("t", "fixes #3", ["Issue 3"])
    stripped = strip_pr_template(f"fixes #3\n\n{typed}")
    assert "fixes #3" in stripped and "13" not in stripped


def test_strip_for_read_back() -> None:
    body = (
        "<!-- Write the summary below -->\r\n## Summary\r\nUse backoff for upload retries.\r\n\r\n"
        "- [x] Tests added\r\n- Keep part size\r\n"
        "<!-- CI automatic block start -->\r\nWorkflow [[PR](https://x)]\r\n<!-- CI automatic block end -->\r\n"
        f"{_decisions_block('Retry with backoff')}\r\n"
    )
    assert strip_for_read_back("  Retry\tuploads ", body) == (
        "Retry uploads\n\n## Summary\nUse backoff for upload retries.\n\n- Keep part size"
    )
    assert strip_for_read_back("Title only", _decisions_block("x")) == "Title only"
    assert strip_for_read_back("", "Body only") == "Body only"
    assert strip_for_read_back("T\ud800", "Pool \udfff size.") == "T?\n\nPool ? size."
