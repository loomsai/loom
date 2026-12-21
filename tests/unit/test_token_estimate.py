"""The response-token estimate: UTF-8 bytes / 4 times the factor of each string's
content class, with the JSON structure around the strings read as json."""

from __future__ import annotations

import json
import math
from typing import Any

import pytest

from server.insights.api.models_cost import CostSummaryRow
from server.observability.token_estimate import (
    BASIS,
    SAMPLE_CHARS,
    TOKEN_CLASS_FACTORS,
    UINT32_MAX,
    classify_leaf,
    estimate_text,
    estimate_value,
)

KIB10 = 10 * 1024
PROSE = ("Each release names its changes in plain words for the people who run it. " * 200)[:KIB10]
TABLE = "\n".join(f"{i}\t{i * 37}\t{i * 1009}" for i in range(20))
CHAT = "\n".join(f"[09:{i:02d}] alice: the deploy finished on the second try" for i in range(6))
DIALOGUE = "\n".join(
    [
        "alice: the deploy finished on the second try",
        "bob: was the first try the cache again",
        "alice: yes, it timed out while warming",
        "bob: then the next release raises its timeout",
    ]
)
ISO_CHAT = "\n".join(
    f"2026-03-0{i}T10:15:00Z bob: please look at the failing check again" for i in range(1, 5)
)
SHELL = "\n".join(
    [
        "$ ls -l build",
        "drwxr-xr-x 2 ci ci 4096 assets",
        "-rw-r--r-- 1 ci ci  812 index.html",
        "the listing above shows what the build wrote to disk",
    ]
)
TRACEBACK = "\n".join(
    [
        "Traceback (most recent call last):",
        '  File "job.py", line 3, in <module>',
        "    run()",
        "ValueError: the input was empty and nothing could be read from it",
    ]
)


def _json_len(value: Any) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode())


def test_prose_counts_its_bytes_over_four() -> None:
    assert classify_leaf(PROSE) == "prose"
    assert estimate_text(PROSE, "prose") == math.ceil(KIB10 / 4 * 1.0)


def test_json_text_in_one_leaf_counts_at_the_json_factor() -> None:
    text = json.dumps({"rows": [{"id": f"row-{i:05d}", "v": i} for i in range(400)]})[:KIB10]
    text = text[: KIB10 - 2] + "]}"
    assert len(text) == KIB10
    assert classify_leaf(text) == "json"
    assert estimate_text(text, classify_leaf(text)) == math.ceil(KIB10 / 4 * 1.15)


def test_a_nested_object_of_short_values_counts_as_json() -> None:
    value = {"items": [{"id": f"k{i}", "n": i, "ok": i % 2 == 0, "v": None} for i in range(300)]}
    expected = _json_len(value) / 4 * 1.15
    assert _json_len(value) > KIB10
    assert abs(estimate_value(value) - expected) <= 0.01 * expected


def test_a_long_leaf_counts_by_its_class_plus_its_structure() -> None:
    structure = _json_len({"text": ""}) / 4 * 1.15
    expected = KIB10 / 4 + structure
    assert abs(estimate_value({"text": PROSE}) - expected) <= 0.005 * expected
    assert estimate_value({"text": PROSE}) == math.ceil(expected)


def test_non_ascii_text_counts_bytes_not_characters() -> None:
    text = "\u20ac" * 1000  # three UTF-8 bytes each
    assert estimate_text(text, "prose") == 750
    assert estimate_value({"t": text}) == math.ceil(3000 / 4 + _json_len({"t": ""}) / 4 * 1.15)


@pytest.mark.parametrize(
    ("text", "cls"),
    [
        (TABLE, "table"),
        ("\n".join(f"| 2026-01-0{i} | {i * 1200} | {i * 3400} |" for i in range(1, 6)), "table"),
        (CHAT, "chat"),
        (DIALOGUE, "chat"),
        (ISO_CHAT, "chat"),
        (SHELL, "shell"),
        (TRACEBACK, "shell"),
        ("  " + json.dumps({"description": "a value long enough to pass the short rule"}), "json"),
    ],
)
def test_each_line_rule_names_its_class(text: str, cls: str) -> None:
    assert classify_leaf(text) == cls


@pytest.mark.parametrize(
    "text",
    [
        # Columns of words, not figures.
        "\n".join(f"name{i}\tsome words here\tand more words" for i in range(6)),
        # Too few lines for a line rule.
        "alice: the deploy finished on the second try\nbob: thanks for checking it",
        # A colon past the speaker's 32 characters.
        "\n".join("a" * 40 + ": the line goes on with plain words" for _ in range(4)),
        # A `Key: value` block names each key once.
        "Decision: keep one cache per session\nReason: reads repeat\nStatus: accepted",
        # Line numbers and URL schemes name no speaker.
        "\n".join(f"{i}: the line the search matched" for i in (12, 40, 88)),
        "\n".join(f"https://docs.example.com/page/{i}" for i in range(4)),
        # An indented key is no speaker.
        "- name: alpha\n  image: registry.example.com/alpha\n"
        "- name: beta\n  image: registry.example.com/beta",
        # One prompt in five lines.
        "$ make\n" + "\n".join("the build went on to the next step" for _ in range(4)),
        # An indented comment is no prompt.
        "def run(job):\n    # read the input first\n    rows = job.read()\n"
        "    # then write what is left\n    job.write(rows)",
        "{ an opening brace that never closes, followed by plain words about it",
    ],
)
def test_text_that_misses_every_rule_is_prose(text: str) -> None:
    assert classify_leaf(text) == "prose"


def test_an_item_kind_wins_over_the_line_rules_but_not_the_short_rule() -> None:
    assert classify_leaf(TABLE, item_kind="tool_definition") == "tool_definition"
    assert classify_leaf(PROSE, item_kind="code") == "code"
    assert classify_leaf("short text", item_kind="table") == "json"
    assert classify_leaf(PROSE, item_kind="not-a-class") == "prose"


def test_a_short_rule_reads_bytes() -> None:
    # 30 characters, 90 bytes: not a short value.
    assert classify_leaf("\u20ac" * 30) == "prose"
    assert classify_leaf("x" * 63) == "json"
    assert classify_leaf("x" * 64) == "prose"


def test_classification_reads_only_the_sample_and_the_estimate_every_byte() -> None:
    head = ("plain words about the release " * (SAMPLE_CHARS // 30 + 1))[:SAMPLE_CHARS]
    tail = "\n" + "\n".join(f"{i}\t{i * 7}\t{i * 13}" for i in range(400_000))
    text = head + tail
    assert len(text) > 5_000_000
    assert classify_leaf(tail) == "table"
    assert classify_leaf(text) == "prose"
    expected = len(text) / 4 + 2 / 4 * 1.15
    assert estimate_value(text) == math.ceil(expected)


def test_a_deep_nest_counts_without_raising() -> None:
    root: list[Any] = []
    node = root
    for _ in range(50_000):
        child: list[Any] = []
        node.append(child)
        node = child
    # The root and its 50,000 descendants, two brackets each.
    assert estimate_value(root) == math.ceil(50_001 * 2 / 4 * 1.15)


def test_a_cycle_ends_and_a_shared_container_counts_where_json_writes_it() -> None:
    loop: list[Any] = []
    loop.append(loop)
    assert estimate_value(loop) == math.ceil(2 / 4 * 1.15)
    shared = {"k": "v"}
    assert estimate_value([shared, shared]) == estimate_value([shared, {"k": "v"}])
    assert estimate_value([shared, shared]) == math.ceil(_json_len([shared, shared]) / 4 * 1.15)


def test_unreadable_values_and_none_are_zero() -> None:
    class _BadDump:
        def model_dump(self, **_: Any) -> Any:
            raise RuntimeError("no")

    class _BadText:
        def __str__(self) -> str:
            raise RuntimeError("no")

    assert estimate_value(None) == 0
    assert estimate_value(_BadDump()) == 0
    assert estimate_value({"x": _BadText()}) == 0


def test_a_value_json_cannot_hold_counts_as_its_text() -> None:
    class _Stamp:
        def __str__(self) -> str:
            return "2026-01-01T00:00:00Z"

    assert estimate_value({"at": _Stamp()}) == estimate_value({"at": "2026-01-01T00:00:00Z"})


def test_the_estimate_never_passes_the_column_bound() -> None:
    class _Huge(str):
        def __len__(self) -> int:
            return 1 << 40

    assert estimate_text(_Huge(), "table") == UINT32_MAX
    assert estimate_value([_Huge()]) == UINT32_MAX


def test_every_class_has_a_factor_and_code_reads_as_prose() -> None:
    assert TOKEN_CLASS_FACTORS["code"] == TOKEN_CLASS_FACTORS["prose"] == 1.0
    assert min(TOKEN_CLASS_FACTORS.values()) == 1.0


def test_the_summary_names_this_basis() -> None:
    assert CostSummaryRow.model_fields["response_tokens_basis"].default == BASIS
