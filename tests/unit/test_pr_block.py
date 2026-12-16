"""`pr_block`: the Loom decisions block of a PR description, rendered, found, spliced and
stripped. CH-free."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.code.domain.pr_lexemes import linked_issues
from server.code.domain.run_links import trailer_run_ids
from server.memory.domain import pr_block as pb
from tests.unit._fake_credentials import AWS_KEY_ID, PRIVATE_KEY_LINES

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "pr_block"
RUN = "cc-5d1c2e9a-7f3b-4c1d-9e2a-0b6f4a8c2d17"
RETRY = pb.BlockEntry(
    key="decision:3f9a0c2e7b1d4a55",
    stage="decided",
    outcome="Retry failed upload parts with exponential backoff and jitter, capped at 60 s.",
    scenario="Retry delay for failed upload parts.",
    reasoning=(
        "A fixed delay makes clients retry in step; the load test showed a 503 burst at every"
        " retry tick."
    ),
    alternatives=(
        "A fixed 5 s delay, because it keeps clients in step.",
        "A client-side retry queue, because the uploader cannot recover its state after a crash.",
    ),
)
PART_SIZE = pb.BlockEntry(
    key="decision:a17c0e44b2d9f310",
    stage="proposed",
    outcome="Keep part size at 8 MiB.",
    scenario="Part size for multipart uploads.",
    reasoning=(
        "Larger parts raise the cost of each retry; smaller ones exceed the store's part-count"
        " limit for 80 GiB files."
    ),
    alternatives=(),
)


def _entry(n: int, **over: object) -> pb.BlockEntry:
    fields: dict[str, object] = {
        "key": f"decision:{n:016x}",
        "stage": "decided",
        "outcome": f"Outcome {n}.",
        "scenario": f"Scenario {n}.",
        "reasoning": f"Reason {n}.",
        "alternatives": (f"Alternative {n}.",),
    }
    return pb.BlockEntry(**{**fields, **over})  # type: ignore[arg-type]


def _block(*entries: pb.BlockEntry, runs: tuple[str, ...] = ("cc-1",)) -> str:
    return pb.render(entries, (), more=0, private=0, run_ids=runs).text


def test_render_matches_the_prd_example() -> None:
    rendered = pb.render([RETRY, PART_SIZE], (), more=1, private=1, run_ids=[RUN])
    assert rendered.text + "\n" == (FIXTURES / "prd_example.md").read_text(encoding="utf-8")
    assert rendered.hash == pb.block_hash(rendered.text.split("\n", 1)[1])
    assert rendered.redacted == 0


def test_render_is_deterministic() -> None:
    def once() -> pb.Rendered:
        return pb.render([_entry(1), _entry(2)], (), more=0, private=0, run_ids=["cc-1"])

    assert once() == once()


def test_collapsed_view_is_at_most_twelve_lines() -> None:
    text = _block(*(_entry(n) for n in range(pb.MAX_SHOWN)))
    collapsed = re.sub(r"</summary>\n.*?\n</details>", "</summary>", text, flags=re.S)
    hidden = re.sub(
        r"^<!-- loom:decisions-start[^\n]*|<!-- loom:decisions-end[^>]*>", "", collapsed
    )
    shown = [line for line in hidden.split("\n") if line]
    assert len(shown) == 12
    assert shown[0] == pb.HEADING and shown[-1] == "Recorded with ClickHouse Loom: run cc-1."


def test_escapes_render_word_for_word() -> None:
    """AC 24: code-like text reads back word for word, and the block holds one fold for
    the decision and no tag, comment, fold, math span or emoji shortcode of its own."""
    outcome = "Return Result<T, E>; never emit <!-- comments --> or :warning: for $(CC) $(LD)"
    reasoning = "The loader's __init__.py closes </details> early, and *every* `caller` | $$x$$."
    entry = _entry(1, outcome=outcome, reasoning=reasoning, alternatives=("[x] -- then -->",))
    rendered = pb.render([entry], (), more=0, private=0, run_ids=["cc-1"])
    block, body = rendered.text, f"Body\n\n{rendered.text}\n"
    found = pb.find_block(body)
    assert isinstance(found, pb.Found) and not found.edited
    assert found.keys == (entry.key,) and [e.line for e in found.entries] == [outcome]
    assert pb.block_claims(found) == (f"{outcome} because {reasoning}",)
    (rejected,) = re.findall(r"^\*\*Rejected:\*\* (.*)$", block, re.M)
    assert pb.unescape(rejected) == "[x] -- then -->"
    assert block.count("<details>") == block.count("</details>") == 1
    assert block.count("<!--") == 2 and block.count("-->") == 2
    assert "$" not in block.replace("<span>$</span>", "") and not re.search(
        r":[a-z0-9_+-]+:", block
    )
    assert pb.splice(body, rendered, found) == pb.Spliced(body, False)  # already current


def test_references_are_inert() -> None:
    """AC 8: no closing keyword, reference, mention or URL survives for GitHub or for the
    PR history's linked issues."""
    text = "fixes #12 @alice GH-12 closes acme/shop#3 acme/shop/issues/4 https://x www.y.org"
    block = _block(_entry(1, outcome=text, reasoning=text, alternatives=(text,)))
    for live in (r"#\d", r"@\w", r"(?i)GH-\d", r"\w://", r"/\d", r"(?i)www\."):
        assert not re.search(live, block), live
    assert linked_issues(block) == []
    assert pb.unescape(pb.folded_text(text, 300)[0]) == text


def test_redaction_counts() -> None:
    rendered = pb.render(
        [_entry(1, reasoning=f"Sign with {AWS_KEY_ID} at upload.")],
        (),
        more=0,
        private=0,
        run_ids=[],
    )
    assert AWS_KEY_ID not in rendered.text and r"Sign with \[redacted\] at upload." in rendered.text
    assert rendered.redacted == 1
    assert pb.clean_field(f"key {AWS_KEY_ID} and [redacted] text", 300) == (
        "key [redacted] and [redacted] text",
        1,
    )


def test_a_key_block_without_its_closing_line_is_masked_through_its_body() -> None:
    """Masking reads the field's lines as written: joined first, the base64 body of a key
    with no closing line would stay after a masked header."""
    key = "\n".join(["-----BEGIN OPENSSH " + "PRIVATE KEY-----", *PRIVATE_KEY_LINES[:3]])
    assert pb.clean_field(f"Pinned the deploy key:\n{key}\n", 400) == (
        "Pinned the deploy key: [redacted]",
        1,
    )


@pytest.mark.parametrize(
    "cap", [pb.OUTCOME_CHARS, pb.SCENARIO_CHARS, pb.REASONING_CHARS, pb.ALTERNATIVE_CHARS]
)
def test_cut_at_word(cap: int) -> None:
    words = "alpha beta gamma, delta; " * 40
    cut = pb.cut_at_word(words, cap)
    assert len(cut) <= cap and cut.endswith("…") and words.startswith(cut[:-1])
    assert not cut[:-1].endswith((" ", ",", ";")) and words[len(cut) - 1] in " ,;"
    assert pb.cut_at_word("x" * (cap + 1), cap) == "x" * (cap - 1) + "…"
    assert pb.cut_at_word("short", cap) == "short"


def _start(sha: str = "0" * 12) -> str:
    return f"<!-- loom:decisions-start v1 keys=decision:{'1' * 16} sha256={sha} -->"


_END = "<!-- loom:decisions-end\nLoom-Run: cc-1\n-->"


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("No block here.\n", None),
        (f"a\n{_start()}\nx\n{_END}\n", pb.Found),
        (f"a\n{_start()}\nx\n", pb.Broken("one_marker")),
        (f"a\n{_END}\n", pb.Broken("one_marker")),
        (f"{_start()}\n{_start()}\n{_END}\n", pb.Broken("two_blocks")),
        (f"{_start()}\n{_END}\n{_END}\n", pb.Broken("two_blocks")),
        (f"{_END}\n{_start()}\n", pb.Broken("end_first")),
        (f"{_start('bad')}\nx\n{_END}\n", pb.Broken("bad_start")),
        (
            f"<!-- loom:decisions-start v0 keys= sha256={'0' * 12} -->\n{_END}\n",
            pb.Broken("bad_start"),
        ),
        (f"{_start()}\n<!-- loom:decisions-end\nLoom-Run: cc-1\n", pb.Broken("bad_end")),
        (f"a\r\n{_start()}\r\nx\r\n{_END.replace(chr(10), chr(13) + chr(10))}\r\n", pb.Found),
        (f" {_start()}\nx\n {_END}\n", None),
    ],
    ids=[
        "none",
        "found",
        "start_only",
        "end_only",
        "two_starts",
        "two_ends",
        "end_first",
        "bad_sha",
        "bad_version",
        "no_close",
        "crlf",
        "indented",
    ],
)
def test_find_block_cases(body: str, expected: object) -> None:
    found = pb.find_block(body)
    if isinstance(expected, type):
        assert isinstance(found, expected)
        assert body[found.start : found.end].replace("\r\n", "\n") == f"{_start()}\nx\n{_END}"
        assert (found.keys, found.run_ids, found.below) == (
            (f"decision:{'1' * 16}",),
            ("cc-1",),
            f"x\n{_END}",
        )
    else:
        assert found == expected


def test_crlf_unedited_is_not_edited() -> None:
    """AC 13: a body re-saved with CRLF line endings is current, not edited."""
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=["cc-1"])
    body = f"Intro\r\n\r\n{rendered.text}\r\nAfter\r\n".replace("\n", "\r\n").replace("\r\r", "\r")
    found = pb.find_block(body)
    assert isinstance(found, pb.Found) and not found.edited
    assert pb.splice(body, rendered, found) == pb.Spliced(body, False)
    changed = pb.splice(body, pb.render([PART_SIZE], (), more=0, private=0, run_ids=[]), found)
    assert changed.changed and changed.body.startswith("Intro\r\n\r\n<!-- loom:")
    assert changed.body.endswith("-->\r\nAfter\r\n")


def test_hand_edit_is_edited() -> None:
    body = _block(RETRY).replace("retry tick", "retry tock")
    found = pb.find_block(body)
    assert isinstance(found, pb.Found) and found.edited
    assert pb.block_claims(found) == ()


def test_splice_keeps_outside_bytes() -> None:
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=["cc-1"])
    before, after = "Top \u00e9\r\n\tmixed\n\n", "\n\x00tail bytes \u2603\r\n"
    body = before + _block(PART_SIZE) + after
    spliced = pb.splice(body, rendered, pb.find_block(body))
    assert spliced == pb.Spliced(before + rendered.text + after, True)
    for text, sep in (("", ""), ("x", "\n\n"), ("x\n", "\n"), ("x\n\n", ""), ("x\r\n\r\n", "")):
        assert pb.splice(text, rendered, None) == pb.Spliced(f"{text}{sep}{rendered.text}\n", True)
    assert pb.splice("x", pb.Rendered("", "", 0), None) == pb.Spliced("x", False)
    assert pb.splice("x", rendered, pb.Broken("two_blocks")) == pb.Spliced(
        "x", False, "block_markers_broken"
    )


def test_splice_too_long() -> None:
    body = "x" * 65_500
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=["cc-1"])
    assert pb.splice(body, rendered, None) == pb.Spliced(body, False, "body_too_long")


def test_empty_state() -> None:
    empty = pb.render_empty(["cc-1"])
    assert (
        "\nNo current decisions to show here. Recorded with ClickHouse Loom: run cc-1.\n"
        in empty.text
    )
    found = pb.find_block(empty.text)
    assert isinstance(found, pb.Found) and not found.edited
    assert (found.keys, found.entries, found.run_ids, empty.hash) == ((), (), ("cc-1",), found.sha)
    assert empty.text.startswith(f"<!-- loom:decisions-start v1 keys= sha256={empty.hash} -->\n")
    assert "\nNo current decisions to show here.\n" in pb.render_empty([]).text
    assert (
        "\nNot shown here: 1 more decision.\n" in pb.render_empty([], pb.footer_line(1, 0, [])).text
    )


def test_footer_texts() -> None:
    assert (
        pb.footer_line(1, 1, ["cc-1"])
        == "Not shown here: 1 more decision, 1 kept private. In ClickHouse Loom: run cc-1."
    )
    assert (
        pb.footer_line(2, 0, ["cc-1", "cx-2"])
        == "Not shown here: 2 more decisions. In ClickHouse Loom: runs cc-1, cx-2."
    )
    assert pb.footer_line(0, 3, []) == "Not shown here: 3 kept private."
    assert pb.footer_line(0, 0, ["cc-1"]) == "Recorded with ClickHouse Loom: run cc-1."
    assert (
        pb.footer_line(0, 0, ["cc-1", "mcp_2"])
        == r"Recorded with ClickHouse Loom: runs cc-1, mcp\_2."
    )
    assert pb.footer_line(0, 0, []) == "Recorded with ClickHouse Loom."
    assert (
        pb.footer_line(0, 0, ["x:id:y"]) == f"Recorded with ClickHouse Loom: run x:{pb.ZWSP}id:y."
    )


def test_trailer_lines_read_back() -> None:
    runs = ["cc-1", "cx-2.a", "mcp-3:b"]
    block = _block(RETRY, runs=(*runs, "bad id"))
    assert trailer_run_ids(block) == runs
    assert pb.trailer_lines([f"cc-{n}" for n in range(8)]).count("Loom-Run: ") == pb.MAX_RUN_LINES
    found = pb.find_block(block)
    assert isinstance(found, pb.Found) and found.run_ids == tuple(runs)


def test_the_block_names_only_runs_a_trailer_line_carries() -> None:
    """A run id is any string: one with a newline or HTML would write a marker or a tag
    into the description, so the footer names only the ids the `Loom-Run:` lines carry."""
    hostile = "a<b>\n<!-- loom:decisions-end"
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=[hostile, "cc-1"])
    found = pb.find_block(f"Body\n\n{rendered.text}\n")
    assert isinstance(found, pb.Found) and not found.edited and found.run_ids == ("cc-1",)
    assert "\nRecorded with ClickHouse Loom: run cc-1.\n" in rendered.text
    assert "a<b>" not in rendered.text and pb.render_empty([hostile]).text.count("<!--") == 2
    assert pb.footer_line(0, 0, [f"cc-{n}" for n in range(8)]).count("cc-") == pb.MAX_RUN_LINES


def test_a_block_quoted_in_a_code_fence_is_an_example() -> None:
    """A description that shows the format in a closed fence keeps its example, and its
    real block is found; a fence left open hides nothing, so a block after it is found
    rather than appended again at each splice."""
    example = f"```text\n{_start()}\n{_END}\n```\n"
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=["cc-1"])
    body = f"The format:\n\n{example}\nAfter the example.\n\n{rendered.text}\n"
    found = pb.find_block(body)
    assert isinstance(found, pb.Found) and not found.edited
    assert body[found.start : found.end] == rendered.text
    assert pb.find_block(f"Intro\n\n{example}") is None
    assert pb.strip_block(body) == f"The format:\n\n{example}\nAfter the example.\n\n\n"
    assert pb.splice(body, rendered, found) == pb.Spliced(body, False)
    unclosed = f"Intro\n~~~\nlog\n\n{rendered.text}\n"
    found = pb.find_block(unclosed)
    assert isinstance(found, pb.Found) and pb.splice(unclosed, rendered, found).changed is False
    assert pb.strip_block(unclosed) == "Intro\n~~~\nlog\n\n\n"


def test_strip_block() -> None:
    block = _block(RETRY)
    assert pb.strip_block(f"Top\r\n\r\n{block}\nAfter\r\n") == "Top\r\n\r\n\nAfter\r\n"
    assert pb.strip_block(f"Top\n\n{block}".replace("\n", "\r\n")) == "Top\r\n\r\n"
    assert pb.strip_block(f"Top\n\n{block}"[:300]) == "Top\n\n"
    lone = "Top\n<!-- loom:decisions-end\nLoom-Run: cc-1\n-->\n"
    assert pb.strip_block(lone) == lone
    assert pb.strip_block("No block.") == "No block."


@pytest.mark.parametrize(
    ("end", "runs"),
    [
        ("<!-- loom:decisions-end\nLoom-Run: cc-1\n--!>", ("cc-1",)),
        ("<!-- loom:decisions-end\nLoom-Run: cc-1\n--->", ("cc-1",)),
        ("<!-- loom:decisions-end\nLoom-Run: cc-1\n---!>", ("cc-1",)),
        ("<!-- loom:decisions-end\nLoom-Run: cc-1\nnote -->", ("cc-1",)),
        ("<!-- loom:decisions-end -->", ()),
    ],
    ids=["bang", "dashes", "dashes_bang", "after_text", "on_the_end_line"],
)
def test_the_block_ends_where_html_ends_its_end_comment(end: str, runs: tuple[str, ...]) -> None:
    """HTML ends a comment at the first `-->` or `--!>`: the forge shows the text after it,
    so that text is the author's and no part of the block."""
    after = "\nLoom-Run: cc-2\nFixes #12\n-->\n"
    body = f"a\n{_start()}\nx\n{end}{after}"
    found = pb.find_block(body)
    assert isinstance(found, pb.Found)
    assert (body[found.end :], found.run_ids) == (after, runs)
    assert pb.strip_block(body) == f"a\n{after}"
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=["cc-1"])
    assert pb.splice(body, rendered, found).body == f"a\n{rendered.text}{after}"


@pytest.mark.parametrize(
    "other",
    ["<!-- TOOL_SUMMARY -->", "<!-- TOOL_SUMMARY\n-->"],
    ids=["one_line", "close_on_its_own_line"],
)
def test_an_end_comment_that_runs_into_another_comment_is_broken(other: str) -> None:
    """With its `-->` lost, the end comment runs, for HTML too, to another comment's close.
    The forge hides the text up to it, so the strip drops it, but the block is not taken
    whole: a splice would delete the other comment's opener."""
    end = f"<!-- loom:decisions-end\nLoom-Run: cc-1\n\nMy notes\n{other}"
    body = f"a\n{_start()}\nx\n{end}\nsummary\n<!-- /TOOL_SUMMARY -->\n"
    found = pb.find_block(body)
    assert found == pb.Broken("bad_end")
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=["cc-1"])
    assert pb.splice(body, rendered, found) == pb.Spliced(body, False, "block_markers_broken")
    assert pb.strip_block(body) == "a\n\nsummary\n<!-- /TOOL_SUMMARY -->\n"


def test_a_block_closed_by_hand_with_a_bang_reads_as_edited() -> None:
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=["cc-1"]).text
    assert rendered.endswith("\n-->")
    sent, bang = pb.find_block(rendered), pb.find_block(rendered[:-3] + "--!>")
    assert isinstance(sent, pb.Found) and isinstance(bang, pb.Found)
    assert (sent.edited, bang.edited) == (False, True)


def test_spaces_after_the_close_are_outside_the_block() -> None:
    rendered = pb.render([RETRY], (), more=0, private=0, run_ids=["cc-1"]).text
    body = f"{rendered}  \nAfter\n"
    found = pb.find_block(body)
    assert isinstance(found, pb.Found) and not found.edited
    assert body[found.end :] == "  \nAfter\n"


def test_block_claims() -> None:
    found = pb.find_block(_block(RETRY, PART_SIZE, _entry(3, reasoning="")))
    assert isinstance(found, pb.Found)
    assert pb.block_claims(found) == (
        f"{RETRY.outcome} because {RETRY.reasoning}",
        f"{PART_SIZE.outcome} because {PART_SIZE.reasoning}",
        "Outcome 3.",
    )


def test_unedited_claims() -> None:
    block = _block(RETRY)
    assert pb.unedited_claims(f"Why.\n\n{block}") == (f"{RETRY.outcome} because {RETRY.reasoning}",)
    assert pb.unedited_claims(block.replace("retry tick", "retry tock")) == ()  # edited
    assert pb.unedited_claims(block.split("\n", 1)[1]) == ()  # an end marker alone: broken
    assert pb.unedited_claims("Why.") == ()


def test_a_fold_without_its_key_line_is_no_entry_and_leaves_the_next_whole() -> None:
    block = _block(RETRY, PART_SIZE)
    broken = block.replace(f"**Loom key:** `{RETRY.key}`\n", "", 1)
    found = pb.find_block(broken)
    assert isinstance(found, pb.Found) and found.edited
    assert [(e.key, e.line, e.stage) for e in found.entries] == [
        (PART_SIZE.key, PART_SIZE.outcome, "proposed")
    ]


def test_kept_entries_render_first_word_for_word_and_the_outcome_line() -> None:
    sent = pb.find_block(_block(RETRY))
    assert isinstance(sent, pb.Found)
    worked = _entry(2, success=True, realized_outcome="503s fell to zero.")
    rendered = pb.render(
        [worked, _entry(3, success=False)], sent.entries, more=0, private=0, run_ids=[]
    )
    found = pb.find_block(rendered.text)
    assert isinstance(found, pb.Found)
    assert found.keys == (RETRY.key, worked.key, "decision:0000000000000003")
    assert found.entries[0].raw == sent.entries[0].raw
    assert "**Outcome:** Worked: 503s fell to zero.\n" in rendered.text
    assert "**Outcome:** Did not work.\n" in rendered.text
    assert pb.preview([worked], sent.entries, pb.footer_line(0, 0, ["mcp_2"])) == "\n".join(
        [
            "Decisions behind this change",
            f"Decision: {RETRY.outcome}",
            "Decision: Outcome 2.",
            "  Context: Scenario 2.",
            "  Why: Reason 2.",
            "  Rejected: Alternative 2.",
            "  Outcome: Worked: 503s fell to zero.",
            "Recorded with ClickHouse Loom: run mcp_2.",
        ]
    )


def test_the_anchor_parser_reads_both_markers() -> None:
    assert pb.is_marker_line(_start()) and pb.is_marker_line("  <!-- loom:decisions-end")
    assert not pb.is_marker_line("<!-- loom:covers src/a.py -->")
