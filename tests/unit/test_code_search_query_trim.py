"""A long question is asked with its rarest words and its first page
: server/code/domain/index/query_trim.py and its seam in
code_search.search — byte-identical inputs under the cap, the rarest-K gate
and the cleaned embedding text over it, the prose a long report is searched by,
and the disclosure counters."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

from server.code.app import search as cs
from server.code.app.search import gather, pipeline
from server.code.app.search.priors import asks_for_docs, asks_for_tests
from server.code.domain.extract.tokenize import code_tokens
from server.code.domain.index import query_trim as qt
from server.settings import settings

# ---- pure -------------------------------------------------------------------

_ISSUE = (
    "Company or project name xAI Describe what's wrong Jaccard Index calculated "
    "incorrectly when two same arrays are passed as arguments. "
    "https://fiddle.clickhouse.com/98b4bdfa-7c05008562fe How to reproduce "
    "SELECT arrayJaccardIndex([1,2],[1,2]) Expected behavior 1.0 Additional context "
    "_No response_ the function lives in ArrayJaccardIndex::executeImpl and "
    "parseQuotaKey is unrelated"
)


def test_strip_boilerplate_removes_the_flattened_headings_and_counts_them() -> None:
    cleaned, n = qt.strip_boilerplate(_ISSUE)
    assert n == 6
    for h in (
        "Company or project name",
        "Describe what's wrong",
        "How to reproduce",
        "Expected behavior",
        "Additional context",
        "_No response_",
    ):
        assert h.lower() not in cleaned.lower()
    assert "Jaccard Index calculated incorrectly" in cleaned
    assert "  " not in cleaned


def test_strip_boilerplate_leaves_a_plain_question_alone() -> None:
    q = "where SETTINGS secret values are masked before the query text is written"
    assert qt.strip_boilerplate(q) == (q, 0)
    # a heading inside a word is not a heading
    assert qt.strip_boilerplate("xhow to reproducex") == ("xhow to reproducex", 0)


def test_identifier_forms_keep_camel_snake_and_qualified_names() -> None:
    keep = qt.identifier_forms("parseQuotaKey quota_key_parser ArrayJaccardIndex::executeImpl x")
    assert {"parsequotakey", "quota_key_parser", "arrayjaccardindex", "executeimpl"} <= keep
    assert "x" not in keep
    # a fiddle / commit hash splits like an identifier but is not one
    assert qt.identifier_forms("see 98b4bdfa-7c05008562fe") == frozenset()


def test_noise_tokens_are_numbers_and_hash_fragments() -> None:
    assert (
        qt.is_noise_token("98b4") and qt.is_noise_token("7c05008562fe") and qt.is_noise_token("256")
    )
    assert not qt.is_noise_token("index") and not qt.is_noise_token("bdfa")  # letters only: a word
    assert not qt.is_noise_token("aes256") and not qt.is_noise_token("u64")


def test_select_rarest_keeps_identifiers_ranks_by_df_and_noise_last() -> None:
    tokens = [
        "or",
        "name",
        "jaccard",
        "index",
        "98b4",
        "arrays",
        "unknownword",
        "parsequotakey",
        "the",
    ]
    df = {
        "or": 32000,
        "name": 60000,
        "jaccard": 12,
        "index": 9000,
        "98b4": 1,
        "arrays": 400,
        "the": 76000,
        "parsequotakey": 3,
    }
    out = qt.select_rarest(tokens, df, 4, keep=frozenset({"parsequotakey"}))
    # first-seen order preserved; identifier kept; the three rarest words after it
    assert out == ["jaccard", "index", "arrays", "parsequotakey"]
    # noise and df-0 tokens fill only when nothing else is left
    out2 = qt.select_rarest(["98b4", "unknownword", "jaccard"], df, 3)
    assert out2 == ["98b4", "unknownword", "jaccard"]
    # the cap is never exceeded and identifiers count against it
    assert len(qt.select_rarest(tokens, df, 2, keep=frozenset({"parsequotakey", "the"}))) == 2


def test_plan_under_the_cap_is_the_raw_input() -> None:
    work: dict[str, int] = {}
    q = "where do we retry uploads in parseQuotaKey"
    p = qt.plan(q, None, 48, work)
    assert not p.active
    assert p.lexical_query == q and p.embed_text == q
    assert p.tokens == code_tokens(q)[:32]
    assert work == {}
    # extra_terms extend the lexical query only, as before
    p2 = qt.plan(q, ["QuotaKey"], 48, work)
    assert p2.lexical_query == q + " QuotaKey" and p2.embed_text == q
    # zero turns the trim off for any length
    p3 = qt.plan(_ISSUE, None, 0, work)
    assert not p3.active and p3.embed_text == _ISSUE and work == {}


def test_plan_over_the_cap_cleans_counts_and_bounds() -> None:
    work: dict[str, int] = {}
    p = qt.plan(_ISSUE, None, 32, work)
    assert p.active and p.tokens_in == len(code_tokens(_ISSUE)) > 32
    assert p.cap == 32 and p.boilerplate_dropped == 6
    assert "company" not in p.all_tokens and "response" not in p.all_tokens
    assert p.embed_text == qt.strip_boilerplate(_ISSUE)[0]
    assert {"arrayjaccardindex", "executeimpl", "parsequotakey"} <= p.keep
    assert work == {
        "query_trimmed_tokens_in": p.tokens_in,
        "query_trimmed_boilerplate_lines_dropped": 6,
    }
    # K never widens the leg's list past its historical bound
    assert qt.plan(_ISSUE, None, 40, {}).cap == 32
    assert qt.plan(_ISSUE, None, 20, {}).cap == 20


def test_embed_text_is_the_first_page() -> None:
    long = " ".join(f"w{i}" for i in range(600))
    assert qt.embed_text_for(long) == " ".join(f"w{i}" for i in range(512))
    assert qt.embed_text_for("short text") == "short text"


# A report as its form renders it: a title, a heading above each field, prose, a pasted
# reproducer and its output, a checklist and a version listing. `zz*` names occur only
# in what is pasted.
_SUBJECT = (
    "Concatenating two datasets along a new dimension loads every variable into memory "
    "when one of them was cast with astype, and the dask graph is computed eagerly. "
    "The result also changes the dtype of the coordinate, which no longer matches the "
    "index of the first dataset, so writing the result to the store fails afterwards."
)
_EXPECTED = (
    "The concatenation should keep the arrays lazy and preserve each dtype without "
    "reading the data, as the documentation of the combine functions says it does."
)
_REPORT = f"""concat fails on datasets with mixed dtypes

### What happened?

{_SUBJECT}

### Minimal example

```python
zz_big_arr = zz_make_arr(10)
print(zz_big_arr.chunk())
```

    zz_indented_call(zz_arg)
>>> zz_prompt_call(1)

- [x] zz_minimal example
- [ ] zz_complete example

<details>
zz_installed versions
</details>
<!-- zz_template comment -->

{{{{{{
zz_wiki_code()
}}}}}}

## What did you expect?

{_EXPECTED}
"""
_PROSE = f"concat fails on datasets with mixed dtypes {_SUBJECT} {_EXPECTED}"


def _one_line(text: str, chars: int = 2000) -> str:
    """The query a caller sends beside a report: its opening, on one line."""
    return " ".join(text.split())[:chars]


def test_prose_drops_pasted_blocks_and_the_lines_that_are_not_prose() -> None:
    assert qt.prose(_REPORT) == _PROSE
    assert "zz" not in qt.prose(_REPORT)
    # a `#` inside a line and a list item are prose; a `~~~` fence is a fence
    assert qt.prose("see #12 and\n- the first item\n~~~\nzz_code\n~~~\nafter") == (
        "see #12 and - the first item after"
    )


def test_prose_keeps_a_heading_that_is_not_a_form_field() -> None:
    # under three headings the text is no form: a heading is its title or its request
    assert qt.prose("# Add tests for concat\nthe body\n## Notes\nmore") == (
        "# Add tests for concat the body ## Notes more"
    )
    # a line that opens with an issue reference is a sentence
    form = "## One\n#1234 regressed this\n## Two\n### Three\nthe rest"
    assert qt.prose(form) == "#1234 regressed this the rest"


def test_prose_reads_a_fence_as_a_line_that_opens_with_its_run() -> None:
    # a run of four backticks closes at four, not at the three inside it
    assert qt.prose("before\n````\n```\nzz_a\n```\nzz_b\n````\nafter") == "before after"
    # a longer run of tildes is an underline, and what follows it is read
    assert qt.prose("The section\n~~~~~~~~~~~\nthe text after") == (
        "The section ~~~~~~~~~~~ the text after"
    )
    # a fence opened deeper than three columns closes at a shallower run too
    nested = "- a\n  - run:\n      ```\n      zz_a\n    ```\n  then it fails\n- next"
    assert qt.prose(nested) == "- a - run: then it fails - next"
    # and not at a run more than three columns deeper than its opener
    deeper = "- the file:\n      ```\n      zz_a\n          ```\n      zz_b\n      ```\n- the rest"
    assert qt.prose(deeper) == "- the file: - the rest"
    # a run inside a line, or one with a backtick after it on its line, is inline code
    assert qt.prose("call ```concat``` on\nthe two") == "call ```concat``` on the two"
    assert qt.prose("```concat``` fails on\nthe two") == "```concat``` fails on the two"


def test_prose_reads_an_unclosed_block_to_the_end() -> None:
    # a text cut inside a fence: what follows the opening is still the pasted code
    assert qt.prose("the title\n```python\nzz_a = zz_b()\nzz_c(zz_a)") == "the title"
    assert qt.prose("the title\n<details>\nzz_versions\nzz_more") == "the title"
    # a closed block ends at its close
    assert qt.prose("the title\n```\nzz_a\n```\nthe rest") == "the title the rest"


def test_prose_drops_checklist_lines() -> None:
    form = "- [x] zz_minimal example\n* [ ] zz_complete example\n  - [X] zz_nested\nthe subject"
    assert qt.prose(form) == "the subject"
    # an indented line under a checklist line is the form's too
    assert qt.prose("- [x] zz_searched\n    zz_for duplicates\nthe subject") == "the subject"


def test_prose_reads_a_block_opener_only_at_a_line_start() -> None:
    # inside a line the opener is a mention, and the prose after it is read
    for mention in ("the <details> element is", "an inline <!-- is", "a {{{ in the template is"):
        assert qt.prose(f"{mention} not rendered\nby the widget") == (
            f"{mention} not rendered by the widget"
        )
    # at a line start, indented or not, it opens a block
    assert qt.prose("the title\n   <!-- zz_note -->\n{{{\nzz_a\n}}}\nthe rest") == (
        "the title the rest"
    )


def test_a_text_pastes_a_block_in_each_form_that_prose_removes_whole() -> None:
    for block in (
        "```python\nzz_code\n```",
        "~~~\nzz_code\n~~~",
        "{{{\nzz_code\n}}}",
        "<details>\nzz_versions\n</details>",
        "<!-- zz_template comment -->",
        "   ```\n   zz_code",  # indented as a list item's text is, and never closed
    ):
        assert qt.pastes_block(f"the title\n{block}\nthe rest"), block
    # what `prose` drops line by line is no block: an indented code line, an
    # interpreter prompt, a task-list line
    for line in ("    zz_code = 1", ">>> zz_code = 1", "- [x] zz_checked"):
        assert not qt.pastes_block(f"the title\n{line}\nthe rest"), line
    assert not qt.pastes_block("the title and the rest, in prose alone")


def test_a_block_opener_inside_a_line_pastes_no_block() -> None:
    for mention in (
        "the <details> element is",
        "an inline <!-- is",
        "a {{{ in the template is",
        "a ``` run is",
    ):
        assert not qt.pastes_block(f"{mention} not rendered\nby the widget"), mention


def test_prose_drops_a_block_and_a_prompt_indented_under_a_list_item() -> None:
    # a fence indented as the item's text is, by more than three spaces too
    steps = "- run the script:\n    ```python\n    zz_call(zz_arg)\n    ```\n- see the error"
    assert qt.prose(steps) == "- run the script: - see the error"
    assert qt.prose("1. expand:\n    <details>\n    zz_versions\n    </details>\n2. read") == (
        "1. expand: 2. read"
    )
    # a run deeper than the opener's indent is the block's own text and does not close it
    nested = "- the file:\n  ```\n  zz_a\n        ```\n  zz_b\n  ```\n- the rest"
    assert qt.prose(nested) == "- the file: - the rest"
    # a prompt line and its continuation, under an item and under a sentence
    session = "- in a shell:\n  >>> zz_call(\n  ...     zz_arg)\n  3\n- see the error"
    assert qt.prose(session) == "- in a shell: 3 - see the error"
    assert qt.prose("I ran:\n  >>> zz_call()\n  ValueError\nand it failed") == (
        "I ran: ValueError and it failed"
    )


def test_prose_keeps_a_list_item_past_a_removed_block_and_a_prompt_line() -> None:
    # the item's own text after a block indented as the item's text is
    assert qt.prose("1. run:\n    ```\n    zz\n    ```\n    then it fails\n2. next") == (
        "1. run: then it fails 2. next"
    )
    listing = "1. expand:\n    <details>\n    zz_versions\n    </details>\n    then read\n2. go"
    assert qt.prose(listing) == "1. expand: then read 2. go"
    # a text whose lines end with a carriage return, as a web form posts them
    posted = "1. run:\r\n    ```\r\n    zz\r\n    ```\r\n    then it fails\r\n2. next"
    assert qt.prose(posted) == "1. run: then it fails 2. next"
    # the output under a prompt line, and under the line that continues it
    assert qt.prose("- in a shell:\n    >>> zz_call()\n    3\n- see the error") == (
        "- in a shell: 3 - see the error"
    )
    session = "- in a shell:\n    >>> zz_call(\n    ...     zz_arg)\n    3\n- see the error"
    assert qt.prose(session) == "- in a shell: 3 - see the error"
    # a blank line after the block still ends the item
    assert qt.prose("1. run:\n    ```\n    zz\n    ```\n\n    zz_call()\n2. next") == (
        "1. run: 2. next"
    )
    # under no item, an indented line after a block or a prompt's output is code
    assert qt.prose("I ran:\n```\nzz\n```\n    zz_call()\nand it failed") == (
        "I ran: and it failed"
    )
    assert qt.prose(">>> zz_call()\n3\n    zz_more()\nand it failed") == "3 and it failed"


def test_prose_keeps_the_indented_lines_of_a_list_item() -> None:
    # directly under a list item: its wrapped text and a nested item
    items = "- the first step wraps\n    onto a second line\n    - a nested detail\n1. then\n\tthis"
    assert qt.prose(items) == (
        "- the first step wraps onto a second line - a nested detail 1. then this"
    )
    # a nested item under an item whose text wraps by two spaces
    assert qt.prose("* the item\n  wraps here\n    * nested") == "* the item wraps here * nested"
    # after a blank line an indented line is code, under a list item too
    assert qt.prose("- run this:\n\n    zz_call(zz_arg)\n\nthe rest") == "- run this: the rest"
    # an indented item under no item, and the lines of a pasted diff, are code
    assert qt.prose("the config:\n    - zz_uses: zz_action\n      zz_with: 1") == "the config:"
    assert qt.prose("-    zz_old(zz_a)\n     zz_context(zz_b)\nthe rest") == (
        "- zz_old(zz_a) the rest"
    )


def test_prose_reads_a_prompt_line_and_the_lines_that_continue_it() -> None:
    session = ">>> for zz_i in zz_items:\n...     zz_call(zz_i)\n...\n3\nThis is wrong."
    assert qt.prose(session) == "3 This is wrong."
    # `...` under no prompt is a sentence, and so is one that is no continuation
    assert qt.prose("... and so on\n>>> zz_a\n.../site-packages/zz.py in compare") == (
        "... and so on .../site-packages/zz.py in compare"
    )
    # in a text with a quote line one or two levels deep, `>>>` is a quote
    assert qt.prose(">>> the first reply\n>> the second\n> the third") == (
        ">>> the first reply >> the second > the third"
    )
    # a quote line is read at any indent, as a prompt line is
    assert qt.prose("- the replies:\n    > the second\n    >>> the first reply\n- end") == (
        "- the replies: > the second >>> the first reply - end"
    )
    # deeper than three levels it never was a prompt
    assert qt.prose(">>>> four levels deep") == ">>>> four levels deep"


def test_search_text_is_the_prose_of_a_long_report() -> None:
    query = _one_line(_REPORT)
    assert qt.search_text(query, _REPORT, 48) == _PROSE
    # sent alone with its line breaks, the query is the report
    assert qt.search_text(_REPORT, "", 48) == _PROSE
    # the prose is read no further than the length the caller cut the query to
    cut = _one_line(_REPORT, 400)
    assert len(_PROSE) > 400 and len(code_tokens(cut)) > 48
    assert qt.search_text(cut, _REPORT, 48) == _PROSE[:400]


def test_search_text_keeps_the_title_a_heading_holds() -> None:
    # a title written as a heading still says what the report asks for
    report = f"# Add tests for concat with mixed dtypes\n\n{_SUBJECT}\n\n{_EXPECTED}\n"
    pasted = report + "\n```python\nzz_big_arr = zz_make_arr(10)\n```\n"
    with patch.object(settings, "code_search_query_max_tokens", 48):
        for text in (report, pasted):
            read = qt.search_text(_one_line(text), text, 48)
            assert "Add tests for concat" in read and "zz" not in read
            assert asks_for_tests(read)


def test_search_text_of_a_short_prose_lead_is_the_query() -> None:
    # mostly code: the prose alone is under the cap, so the report is searched as sent
    code = "\n".join(f"zz_name_{i} = zz_call_{i}(zz_arg_{i})" for i in range(30))
    report = f"concat fails on datasets with mixed dtypes\n\n```python\n{code}\n```\n"
    query = _one_line(report)
    assert len(code_tokens(query)) > 48 >= len(code_tokens(qt.prose(report)))
    assert qt.search_text(query, report, 48) is query
    assert qt.search_text(report, "", 48) is report


def test_search_text_of_a_report_with_no_code_is_the_query() -> None:
    report = f"concat fails on datasets with mixed dtypes\n\n{_SUBJECT}\n\n{_EXPECTED}\n"
    query = _one_line(report)
    assert len(code_tokens(query)) > 48
    assert qt.search_text(query, report, 48) is query
    # its own line breaks are kept: the embedding reads the text as sent
    assert qt.search_text(report, "", 48) is report
    # under the cap, and with the trim off, nothing is read but the query
    short, long = "where is concat", _one_line(_REPORT)
    assert qt.search_text(short, _REPORT, 48) is short
    assert qt.search_text(long, _REPORT, 0) is long


# ---- through the service ------------------------------------------------------

_UNIT = dict(
    scope="f",
    kind="function",
    start_line=1,
    end_line=5,
    content="x",
    symbol_ids=[],
    context_description="",
)


class _Repo:
    """Records the token lists the two lexical statements bind."""

    def __init__(self, df: dict[str, int]) -> None:
        self.df = df
        self.stats_tokens: list[str] = []
        self.scan_tokens: list[str] = []
        self.scan_idfs: list[float] = []

    async def code_corpus_stats(self, org: str, ns: str, tokens: list[str]) -> Any:
        self.stats_tokens = list(tokens)
        return {t: self.df[t] for t in tokens if t in self.df}, 1000, 50.0

    async def lexical_search_chunks(
        self, org: str, ns: str, model: str, tokens: list[str], idfs: list[float], **k: Any
    ) -> list[dict[str, Any]]:
        self.scan_tokens = list(tokens)
        self.scan_idfs = list(idfs)
        return [{"chunk_id": "a", "lex_score": 4.0, "path": "src/a.cpp", **_UNIT}]

    async def vector_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return []

    async def symbols_fuzzy(self, *a: Any, **k: Any) -> list[Any]:
        return []

    async def unit_signals(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}


class _Emb:
    model_name = "m"

    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed(self, text: str) -> list[float]:
        self.texts.append(text)
        return [0.1, 0.2, 0.3]


_SHORT = "where do we retry uploads in parseQuotaKey"
# every token of the issue is "known" at a df that makes the common words common
_DF = {t: 5 for t in code_tokens(_ISSUE)}
_DF.update(
    {
        "or": 32000,
        "name": 60000,
        "the": 76000,
        "when": 20000,
        "two": 9000,
        "same": 8000,
        "are": 27000,
        "as": 49000,
        "arguments": 3000,
        "https": 4000,
        "clickhouse": 38000,
        "in": 70000,
        "and": 60000,
        "is": 75000,
        "com": 5000,
        "fiddle": 200,
        "function": 15000,
        "lives": 900,
        "unrelated": 300,
    }
)


def _run(
    repo: _Repo,
    query: str,
    emb: _Emb | None = None,
    *,
    max_tokens: int = 48,
    report_prose: bool = False,
    **kw: Any,
) -> Any:
    with (
        patch.object(settings, "code_fusion_signals", False),
        patch.object(settings, "code_search_pr_leg", "off"),
        patch.object(settings, "code_search_query_max_tokens", max_tokens),
        patch.object(settings, "code_search_report_prose", report_prose),
    ):
        return asyncio.run(cs.search(repo, "o", "n", query=query, top_k=3, embedder=emb, **kw))


def test_a_short_question_is_byte_identical_with_the_trim_on_or_off() -> None:
    on_repo, off_repo = _Repo(_DF), _Repo(_DF)
    on_emb, off_emb = _Emb(), _Emb()
    # two computed searches compared read for read: the corpus-statistics
    # cache would serve the second one's, so bypass it
    with patch.object(settings, "code_corpus_stats_ttl_s", 0):
        on = _run(on_repo, _SHORT, on_emb, max_tokens=48)
        off = _run(off_repo, _SHORT, off_emb, max_tokens=0)
    expected = code_tokens(_SHORT)
    assert on_repo.stats_tokens == off_repo.stats_tokens == expected
    assert on_repo.scan_tokens == off_repo.scan_tokens == expected
    assert on_repo.scan_idfs == off_repo.scan_idfs
    assert on_emb.texts == off_emb.texts == [_SHORT]
    for res in (on, off):
        assert not any(k.startswith("query_trimmed") for k in res.retrieval_work)
        assert "query_trimmed" not in res.score_explanation


def test_a_long_question_asks_with_its_rarest_words_and_its_cleaned_page() -> None:
    repo, emb = _Repo(_DF), _Emb()
    res = _run(repo, _ISSUE, emb, max_tokens=32)
    cleaned = qt.strip_boilerplate(_ISSUE)[0]
    all_tokens = code_tokens(cleaned)
    # the stats read probes every token of the cleaned question, none of the headings
    assert repo.stats_tokens == all_tokens
    assert "company" not in repo.stats_tokens and "response" not in repo.stats_tokens
    # the scan keeps 32 of them: the identifiers always, the common words never
    assert len(repo.scan_tokens) == 32 == len(repo.scan_idfs)
    assert {"arrayjaccardindex", "executeimpl", "parsequotakey"} <= set(repo.scan_tokens)
    assert {"or", "name", "the", "is", "in", "and", "as"}.isdisjoint(repo.scan_tokens)
    assert repo.scan_tokens == qt.select_rarest(all_tokens, _DF, 32, qt.identifier_forms(cleaned))
    assert "jaccard" in repo.scan_tokens and "incorrectly" in repo.scan_tokens
    # noise fragments of the fiddle hash are not among the 32 (enough words remain)
    assert "98b4bdfa" not in repo.scan_tokens and "7c05008562fe" not in repo.scan_tokens
    # the vector leg embedded the cleaned text
    assert emb.texts == [cleaned]
    w = res.retrieval_work
    assert w["query_trimmed_tokens_in"] == len(code_tokens(_ISSUE))
    assert w["query_trimmed_tokens_used"] == 32
    assert w["query_trimmed_boilerplate_lines_dropped"] == 6
    assert (
        f"query_trimmed(tokens_in={w['query_trimmed_tokens_in']}, tokens_used=32, "
        "boilerplate_lines_dropped=6)"
    ) in res.score_explanation


def test_the_setting_drives_the_trim_and_zero_turns_it_off() -> None:
    n_in = len(code_tokens(_ISSUE))
    with (
        patch.object(settings, "code_fusion_signals", False),
        patch.object(settings, "code_search_pr_leg", "off"),
        patch.object(settings, "code_search_query_max_tokens", n_in - 1),
    ):
        on_repo = _Repo(_DF)
        on = asyncio.run(
            cs.search(
                on_repo,
                "o",
                "n",
                query=_ISSUE,
                top_k=3,
                embedder=None,
                legs="lexical",
            )
        )
    with (
        patch.object(settings, "code_fusion_signals", False),
        patch.object(settings, "code_search_pr_leg", "off"),
        patch.object(settings, "code_search_query_max_tokens", 0),
    ):
        off_repo = _Repo(_DF)
        off = asyncio.run(
            cs.search(
                off_repo,
                "o",
                "n",
                query=_ISSUE,
                top_k=3,
                embedder=None,
                legs="lexical",
            )
        )
    assert on.retrieval_work["query_trimmed_tokens_used"] == 32
    assert "query_trimmed_tokens_in" not in off.retrieval_work
    assert off_repo.scan_tokens == code_tokens(_ISSUE)[:32]
    assert off_repo.scan_tokens[0] == "company"  # the reading-order list, as before
    # a cap above the question's length leaves it alone too
    with (
        patch.object(settings, "code_fusion_signals", False),
        patch.object(settings, "code_search_pr_leg", "off"),
        patch.object(settings, "code_search_query_max_tokens", 512),
    ):
        wide_repo = _Repo(_DF)
        asyncio.run(
            cs.search(
                wide_repo,
                "o",
                "n",
                query=_ISSUE,
                top_k=3,
                embedder=None,
                legs="lexical",
            )
        )
    assert wide_repo.scan_tokens == code_tokens(_ISSUE)[:32]


def test_a_long_report_is_searched_by_its_prose_and_named_from_the_text_as_sent() -> None:
    """Under `code_search_report_prose` the lexical leg, the embedding and the priors
    read the prose of a long report; the definition leg and a reranker read the text as
    sent, pasted code included."""
    named: list[tuple[str, str]] = []
    ranked: list[tuple[str, str]] = []

    async def definition_leg(*a: Any, query: str, report: str, **k: Any) -> list[dict[str, Any]]:
        named.append((query, report))
        return []

    rank_units = pipeline._rank_units

    async def rank(*a: Any, query: str, rerank_query: str, **k: Any) -> Any:
        ranked.append((query, rerank_query))
        return await rank_units(*a, query=query, rerank_query=rerank_query, **k)

    df = {t: 5 for t in code_tokens(_REPORT)}
    query = _one_line(_REPORT)
    # two computed searches compared read for read: bypass the corpus-statistics cache
    with (
        patch.object(gather, "_definition_leg", definition_leg),
        patch.object(pipeline, "_rank_units", rank),
        patch.object(settings, "code_corpus_stats_ttl_s", 0),
    ):
        repo, emb = _Repo(df), _Emb()
        res = _run(repo, query, emb, report=_REPORT, report_prose=True)
        alone_repo, alone_emb = _Repo(df), _Emb()
        _run(alone_repo, _REPORT, alone_emb, report_prose=True)
    assert repo.stats_tokens == alone_repo.stats_tokens == code_tokens(_PROSE)
    assert not any(t.startswith("zz") for t in repo.scan_tokens)
    assert {"concat", "dtypes", "astype", "dask", "memory"} <= set(repo.scan_tokens)
    assert emb.texts == alone_emb.texts == [_PROSE]
    # the priors read the prose; a reranker reads the query as sent
    assert ranked == [(_PROSE, query), (_PROSE, _REPORT)]
    # the names and frames of the pasted code are read from the text as sent
    assert named == [(_PROSE, _REPORT), (_PROSE, _REPORT)]
    # the trace says which text each count is of
    w = res.retrieval_work
    assert w["query_as_sent_tokens_in"] == len(code_tokens(query))
    assert w["query_trimmed_tokens_in"] == len(code_tokens(_PROSE))
    assert (
        f"query_prose(tokens_as_sent={len(code_tokens(query))}), "
        f"query_trimmed(tokens_in={len(code_tokens(_PROSE))}, "
    ) in res.score_explanation


def _reads(report: str, **kw: Any) -> tuple[list[str], list[str], Any]:
    """One search of `report`, sent as a query cut from it beside it: the tokens the
    corpus statistics were read for, the texts embedded, and the result."""
    repo, emb = _Repo({t: 5 for t in code_tokens(report)}), _Emb()
    with patch.object(settings, "code_corpus_stats_ttl_s", 0):
        res = _run(repo, _one_line(report), emb, report=report, **kw)
    return repo.stats_tokens, emb.texts, res


def test_a_long_report_is_searched_as_sent_unless_the_deployment_reads_its_prose() -> None:
    query = _one_line(_REPORT)
    stats, embedded, res = _reads(_REPORT)
    assert stats == code_tokens(query) and embedded == [query]
    assert "query_as_sent_tokens_in" not in res.retrieval_work
    assert res.retrieval_work["query_trimmed_tokens_in"] == len(code_tokens(query))
    assert "query_prose" not in res.score_explanation


def test_a_prose_that_asks_for_something_else_is_not_read() -> None:
    """A caller reads whether tests or documentation were asked for from the query it
    sent. A prose whose opening asks for something else would have the index rank what
    the caller then drops, so such a report is searched as sent."""
    code = "```python\nzz_big_arr = zz_make_arr(10)\nprint(zz_big_arr.chunk())\n```"
    body = f"{_SUBJECT}\n\n{_EXPECTED}\n"
    # the request sits after the pasted code: the prose opens with it, the query does not
    late = f"concat fails on mixed dtypes\n\n{code}\n\nPlease add a regression test.\n\n{body}"
    # a test word only in the code the report opens with
    early = f"concat fails on mixed dtypes\n\n```\nzz_pytest_run = pytest.main()\n```\n\n{body}"
    # the same for documentation
    docs = f"concat fails on mixed dtypes\n\n{code}\n\nThe changelog entry is wrong.\n\n{body}"
    with patch.object(settings, "code_search_query_max_tokens", 48):
        for report, asks in (
            (late, asks_for_tests),
            (early, asks_for_tests),
            (docs, asks_for_docs),
        ):
            query = _one_line(report)
            lead = qt.search_text(query, report, 48)
            assert lead is not query and asks(lead) != asks(query)
            stats, embedded, res = _reads(report, report_prose=True)
            assert stats == code_tokens(query) and embedded == [query]
            assert "query_as_sent_tokens_in" not in res.retrieval_work
    # with the request in the title both ask alike, and the prose is read
    titled = f"Add a regression test for concat on mixed dtypes\n\n{code}\n\n{body}"
    stats, embedded, res = _reads(titled, report_prose=True)
    assert embedded == [qt.prose(titled)] and "zz" not in embedded[0]
    assert res.retrieval_work["query_as_sent_tokens_in"] == len(code_tokens(_one_line(titled)))
