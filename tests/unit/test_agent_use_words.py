"""The dashboard's words for the server's codes (frontend/src/lib/agentUseWords.ts, and
frontend/src/lib/diagramWords.ts for code.diagram) cover each closed set the server answers
with, no more and no fewer: a code the server adds without words fails here rather than
reaching a person as a code. The reasons table of the docs page
(docs/features/code-index/agent-use.md) says what those words say."""

from __future__ import annotations

import re
from collections.abc import Iterable
from pathlib import Path

import pytest

from server.code.domain.agent_use import (
    EMPTY_REASONS,
    NEW_OP_KEYS,
    NOTE_CODES,
    READ_TOOLS,
    SEARCH_PROGRAMS,
    SEARCH_TOOLS,
)
from server.code.domain.clients import CLIENT_IDS, CLIENT_LABELS, REPORT_CLIENTS
from server.code.domain.diagram import REPLY_CAUSES, REPLY_TIERS
from server.code.domain.hook_events import (
    DECISIONS,
    FOLLOWS,
    NO_FULL_ANSWER_REASONS,
    RAN_LOCALLY_REASONS,
    REASONS_BY_DECISION,
)

WORDS = "frontend/src/lib/agentUseWords.ts"
DIAGRAM_WORDS = "frontend/src/lib/diagramWords.ts"
DOCS = "docs/features/code-index/agent-use.md"
# An entry's key at exactly two spaces, bare or quoted; Biome may wrap its value onto the
# lines below, which sit deeper.
_KEY = re.compile(r'^  "?([a-z_:.-]+)"?: ', re.MULTILINE)
# An entry whose value is one string on its line.
_STRING_ENTRY = re.compile(r'^  "?([a-z_:.-]+)"?: "([^"]*)",$', re.MULTILINE)
# A REASON_WORDS entry: its key, then the badge's words and the tip, wrapped or not.
_REASON_ENTRY = re.compile(r'^  "?([a-z_]+)"?: \[\s*"([^"]*)",\s*"([^"]*)",?\s*\]', re.MULTILINE)
# A tool-name set: its names on the one line it is declared on.
_NAME_SET = re.compile(r"^export const (\w+) = new Set\(\[(.*)\]\);$", re.MULTILINE)
# REPORT_CLIENT_ORDER: CLIENT_ORDER less the one client the report does not count.
_REPORT_ORDER = re.compile(
    r'^export const REPORT_CLIENT_ORDER = CLIENT_ORDER\.filter\(\(c\) => c !== "([a-z-]+)"\);$',
    re.MULTILINE,
)


def _read(rel: str) -> str:
    return (Path(__file__).resolve().parents[2] / rel).read_text()


def _block(name: str, rel: str = WORDS) -> str:
    """The lines of one exported map in `rel`, up to its closing brace (`};` or `} as const;`)."""
    text = _read(rel)
    start = text.index(f"export const {name}")
    return text[start : text.index("\n}", start)]


def _keys(name: str, rel: str = WORDS) -> set[str]:
    return set(_KEY.findall(_block(name, rel)))


@pytest.mark.parametrize(
    ("name", "server", "rel"),
    [
        ("DECISION_WORDS", DECISIONS, WORDS),
        ("DECISION_STATE", DECISIONS, WORDS),
        ("REASON_WORDS", {r for rs in REASONS_BY_DECISION.values() for r in rs if r}, WORDS),
        ("FOLLOW_WORDS", FOLLOWS, WORDS),
        ("FOLLOW_TIPS", FOLLOWS, WORDS),
        ("EMPTY_WORDS", EMPTY_REASONS, WORDS),
        ("NOTE_PLACEMENT", NOTE_CODES, WORDS),
        ("NEW_OP_WORDS", NEW_OP_KEYS, WORDS),
        ("DIAGRAM_CAUSE_WORDS", REPLY_CAUSES, DIAGRAM_WORDS),
        ("TIER_WORDS", REPLY_TIERS, DIAGRAM_WORDS),
    ],
)
def test_each_code_the_server_answers_has_words(name: str, server: Iterable[str], rel: str) -> None:
    keys = _keys(name, rel)
    missing, extra = sorted(set(server) - keys), sorted(keys - set(server))
    assert not missing and not extra, f"edit {name} in {rel}: missing {missing}, extra {extra}"


def test_each_client_reads_as_the_server_labels_it_in_its_order() -> None:
    # CLIENT_ORDER is the map's key order: the tables list clients in the server's order.
    entries = _STRING_ENTRY.findall(_block("CLIENT_LABELS"))
    assert [k for k, _ in entries] == list(CLIENT_IDS), f"edit CLIENT_LABELS in {WORDS}"
    assert dict(entries) == dict(CLIENT_LABELS), f"edit CLIENT_LABELS in {WORDS}"


def test_the_client_filter_offers_the_clients_the_report_counts_in_its_order() -> None:
    left_out = _REPORT_ORDER.search(_read(WORDS))
    assert left_out, f"REPORT_CLIENT_ORDER in {WORDS} is not CLIENT_ORDER less one client"
    order = [k for k, _ in _STRING_ENTRY.findall(_block("CLIENT_LABELS")) if k != left_out[1]]
    assert order == list(REPORT_CLIENTS), f"edit REPORT_CLIENT_ORDER in {WORDS}"


@pytest.mark.parametrize(
    ("name", "server"),
    [
        ("READ_TOOL_NAMES", READ_TOOLS),
        ("SEARCH_TOOL_NAMES", SEARCH_TOOLS),
        ("SHELL_SEARCH_PROGRAMS", SEARCH_PROGRAMS),
    ],
)
def test_a_steps_tool_reads_as_the_server_counts_it(name: str, server: frozenset[str]) -> None:
    sets = {n: set(re.findall(r'"([^"]+)"', names)) for n, names in _NAME_SET.findall(_read(WORDS))}
    assert name in sets, f"{name} in {WORDS} is not one `new Set([...])` line"
    missing, extra = sorted(server - sets[name]), sorted(sets[name] - server)
    assert not missing and not extra, f"edit {name} in {WORDS}: missing {missing}, extra {extra}"


def test_setup_reasons_are_reasons_a_call_ran_locally() -> None:
    extra = sorted(_keys("SETUP_REASONS") - RAN_LOCALLY_REASONS)
    assert not extra, f"edit SETUP_REASONS in {WORDS}: not a ran_locally reason: {extra}"


def test_each_note_placed_beside_a_client_has_its_badge() -> None:
    placed = {
        code
        for code, where in _STRING_ENTRY.findall(_block("NOTE_PLACEMENT"))
        if where == "client-badge"
    }
    assert placed and _keys("CLIENT_BADGE_WORDS") == placed, f"edit CLIENT_BADGE_WORDS in {WORDS}"


def _reasons_table() -> list[list[str]]:
    """The cells of each body row of the table under "Why calls ran locally"."""
    text = _read(DOCS)
    lines = text[text.index("**Why calls ran locally**") :].splitlines()
    start = next(i for i, line in enumerate(lines) if line.startswith("|"))
    end = next(i for i in range(start, len(lines)) if not lines[i].startswith("|"))
    return [[c.strip() for c in line.strip("|").split("|")] for line in lines[start + 2 : end]]


def test_the_docs_reasons_table_says_what_the_badges_say() -> None:
    words = {key: (badge, tip) for key, badge, tip in _REASON_ENTRY.findall(_block("REASON_WORDS"))}
    assert set(words) == _keys("REASON_WORDS"), (
        f"REASON_WORDS in {WORDS}: each value is [badge, tip]"
    )
    setup_text = dict(_STRING_ENTRY.findall(_block("SETUP_REASONS")))
    setup = _keys("SETUP_REASONS")
    assert set(setup_text) == setup, f"SETUP_REASONS in {WORDS}: each value is one string"
    table = _reasons_table()
    rows = {code.strip("`"): (badge, meaning) for code, badge, meaning in table}
    assert len(rows) == len(table), f"edit the reasons table in {DOCS}: a reason twice"
    assert set(rows) == RAN_LOCALLY_REASONS | NO_FULL_ANSWER_REASONS, (
        f"edit the reasons table in {DOCS}"
    )
    for code, (badge, meaning) in rows.items():
        assert badge == words[code][0], (
            f"edit `{code}` in {DOCS}: its badge reads {words[code][0]!r}"
        )
        # A fixable reason's meaning is "Can be fixed: " and its fix, which the docs word with
        # code spans.
        if code not in setup:
            assert meaning == words[code][1], (
                f"edit `{code}` in {DOCS}: its tip reads {words[code][1]!r}"
            )
        else:
            fix = setup_text[code]
            assert (
                meaning.removeprefix("Can be fixed: ").replace("`", "") == fix[0].lower() + fix[1:]
            ), f"edit `{code}` in {DOCS}: its fix reads {fix!r}"
    fixable = {code for code, (_, meaning) in rows.items() if meaning.startswith("Can be fixed:")}
    assert fixable == setup, (
        f"edit the reasons table in {DOCS}: the SETUP_REASONS rows read 'Can be fixed:'"
    )
