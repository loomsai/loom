"""The identifier shapes read from a code query, a tracker question or a document match a
run of capitals or digits ending in a word character in linear time. A repeated group whose
body can continue the previous repetition, `(?:[A-Z][a-zA-Z0-9]*)+`, backtracks through
every split of such a run instead: seconds at 25 to 40 characters, growing exponentially."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import pytest

from server.code.domain.idents import embedded_idents, marked_literals, spelled_names
from server.llm import fake
from server.memory.domain.decision_extract import _BARE_CAMEL, sort_mentions
from server.tracker.domain.catalogue import extract_anchors
from tests.unit.code_fixtures import untraced

# Each input takes a backtracking pattern 2 to 10 s, so a regression fails here, not hangs.
CASES = [
    pytest.param(embedded_idents, "Ab" + "A" * 27 + "_", id="code-search-pascal"),
    pytest.param(embedded_idents, "ab" + "A" * 27 + "_", id="code-search-camel"),
    # a dotted run that ends as a path: every part is a place a match could restart
    pytest.param(lambda s: spelled_names(s, 32), "a." * 20000 + "b/", id="code-search-spelled"),
    # a run of slashes: each name is looked up in the paths once
    pytest.param(lambda s: spelled_names(s, 32), "a_b/" * 20000 + "c", id="code-search-paths"),
    pytest.param(lambda s: spelled_names(s, 32), "a_b/c " * 20000, id="code-search-slashes"),
    # a run of receivers: each is dropped once
    pytest.param(lambda s: spelled_names(s, 32), "self." * 20000 + "b", id="code-search-receivers"),
    # a run of Python blocks, a call in each: a call is looked up in the blocks once
    pytest.param(lambda s: spelled_names(s, 32), "```py\nf_x(\n" * 20000, id="code-search-blocks"),
    # an opening fence that never ends its line, and blocks that never close
    pytest.param(lambda s: spelled_names(s, 32), "```" + " " * 20000 + "x", id="code-search-fence"),
    pytest.param(lambda s: spelled_names(s, 32), "~~~py\n```py\n" * 20000, id="code-search-open"),
    # a Python block of exception lines, and one of lines that never get to their colon
    pytest.param(
        lambda s: spelled_names(s, 32),
        "```py\n" + "E  a.b: f_x(\n" * 20000,
        id="code-search-raised",
    ),
    pytest.param(
        lambda s: spelled_names(s, 32),
        "```py\n" + ("E" + " " * 200 + "a" * 200 + "\n") * 500,
        id="code-search-unraised",
    ),
    # a string of escaped quotes that never closes, one continued over CRLF line ends,
    # and a path that never gets to its colon
    pytest.param(
        lambda s: spelled_names(s, 32),
        "```py\n" + '"' + '\\"' * 20000 + "\\",
        id="code-search-escapes",
    ),
    pytest.param(
        lambda s: spelled_names(s, 32),
        "```py\n" + '"' + "\\\r\n" * 20000 + "\\",
        id="code-search-continued",
    ),
    pytest.param(lambda s: spelled_names(s, 32), "```py\n" + "a/" * 20000, id="code-search-path"),
    # a hyphenated run after a quote that never closes, after the hyphens of an option,
    # and a run of quoted ones: each character is read from one opening mark
    pytest.param(lambda s: marked_literals(s, 8), "'" + "a-" * 20000, id="code-search-quoted"),
    pytest.param(lambda s: marked_literals(s, 8), "--" + "a-" * 20000, id="code-search-option"),
    pytest.param(lambda s: marked_literals(s, 8), "`a-b-c`d" * 20000, id="code-search-literals"),
    pytest.param(extract_anchors, "Ab" + "0" * 25 + "_", id="tracker-anchors"),
    pytest.param(lambda s: sort_mentions([s], s), "Ab" + "A" * 27 + "_", id="decision-mentions"),
    pytest.param(fake._CAMEL_RE.findall, "Ab" + "A" * 27 + "_", id="fake-mentions"),
]


@pytest.mark.parametrize(("call", "text"), CASES)
def test_a_long_identifier_run_is_matched_in_linear_time(
    call: Callable[[str], Any], text: str
) -> None:
    # Timed `untraced`, so neither the unit job's coverage tracer, which multiplies the
    # Python around a match, nor a full collection over earlier tests' heap counts; a
    # backtracking match runs in C and costs the same either way.
    with untraced():
        start = time.process_time()
        call(text)
        spent = time.process_time() - start
    assert spent < 1.0


def test_the_shapes_still_match_what_they_named() -> None:
    assert embedded_idents("getUser and FooBar and foo_bar") == {"getuser", "foobar", "foo_bar"}
    assert spelled_names("getUser and Foo.bar()", 32)[0] == [("getUser",), ("Foo", "bar")]
    assert marked_literals("`line-too-long` under --dry-run", 8) == ["line-too-long", "dry_run"]
    assert extract_anchors("why does MergeTreeData crash").components == ["MergeTreeData"]
    assert extract_anchors("why does S3Queue leak").components == ["S3Queue"]
    assert _BARE_CAMEL.match("StorageMergeTree") and not _BARE_CAMEL.match("Storage")
    assert fake._CAMEL_RE.findall("call FooBar now") == ["FooBar"]
