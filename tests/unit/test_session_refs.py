"""Session refs, phrase patterns, excerpts, labels and fusion (server.knowledge.domain.session_refs)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from pathlib import Path

import pytest

from server.knowledge.app import session_search
from server.knowledge.app.conversations import _wire_hit
from server.knowledge.domain.session_refs import (
    CONVERSATIONS_HEADER,
    HISTORY_CUE_WORDS,
    MINE_NOTE,
    MORE_TURNS,
    NO_SESSION,
    PER_SESSION,
    RRF_K,
    TOKEN_NOTE,
    NoSession,
    SessionHit,
    by_label,
    cap_per_session,
    excerpt,
    first_holder,
    fit_lines,
    format_ref,
    parse_ref,
    phrase_pattern,
    reach_note,
    rrf,
    turn_line,
    turn_line_from_wire,
)


@pytest.mark.parametrize("sid", ["t-1", "a#b", "50%/x y", "ü" * 10])
def test_a_ref_round_trips(sid: str) -> None:
    ref = format_ref(sid, 7)
    assert ref.startswith("session:") and ref.endswith("#7")
    parsed = parse_ref(ref)
    assert (parsed.session_id, parsed.turn) == (sid, 7)


@pytest.mark.parametrize(
    "ref", ["t-1#2", "session:t-1", "session:#2", "session:t-1#0", "session:t-1#x"]
)
def test_parse_ref_refuses_what_format_ref_cannot_write(ref: str) -> None:
    with pytest.raises(ValueError):
        parse_ref(ref)


@pytest.mark.parametrize("sid", ["-", "%2D"])
def test_parse_ref_refuses_sentinel(sid: str) -> None:
    with pytest.raises(NoSession, match=re.escape(NO_SESSION)):
        parse_ref(f"session:{sid}#1")
    assert issubclass(NoSession, ValueError)


def test_parse_ref_refuses_a_session_id_past_the_bound() -> None:
    with pytest.raises(ValueError, match="too long"):
        parse_ref(format_ref("x" * 257, 1))


def test_a_ref_is_read_in_the_first_namespace_that_holds_it_from_its_recording() -> None:
    holders = {("team", "evidence"), ("team", "conversation"), ("other", "conversation")}
    assert first_holder(holders, ["home", "team", "other"]) == ("team", "conversation")
    assert first_holder({("team", "evidence")}, ["home", "team"]) == ("team", "evidence")
    # a namespace the caller does not read is never chosen
    assert first_holder({("elsewhere", "conversation")}, ["home", "team"]) is None


def test_a_phrase_matches_its_words_in_order_at_word_bounds() -> None:
    pattern = phrase_pattern("  Connection  RESET ")
    assert pattern == r"\bconnection\s+reset\b"
    assert re.search(pattern, "the connection\n reset again")
    assert not re.search(pattern, "the connection preset")
    assert not re.search(pattern, "reset connection")
    # punctuation is literal, and an end that is not a word character takes no boundary
    assert phrase_pattern("v1.2 (beta)") == r"\bv1\.2\s+\(beta\)"
    assert phrase_pattern("   ") == ""


def test_rrf_sums_weighted_reciprocal_ranks() -> None:
    scores = rrf([(["a", "b"], 1.0), (["b", "c"], 0.5)])
    assert scores["a"] == pytest.approx(1 / (1 + RRF_K))
    assert scores["b"] == pytest.approx(1 / (2 + RRF_K) + 0.5 / (1 + RRF_K))
    assert scores["c"] == pytest.approx(0.5 / (2 + RRF_K))


def test_an_excerpt_is_centred_on_the_first_needle_it_holds() -> None:
    text = "start " + "x " * 200 + "the ECONNRESET came back " + "y " * 200 + "end"
    out = excerpt(text, ["", "econnreset", "start"], 40)
    assert out.startswith("…") and out.endswith("…")
    assert "ECONNRESET" in out and len(out) == 42
    # whitespace runs print as one space; a short turn is whole
    assert excerpt("a\n\n  b", ["b"], 40) == "a b"
    # no needle found (a meaning hit): the head
    assert excerpt(text, ["absent"], 10) == "start x x …"
    # a match near the end keeps the window inside the text
    assert excerpt(text, ["end"], 10).endswith("y y end")


def test_by_label_names_who_said_a_turn() -> None:
    mine = ["human:me@x"]
    assert by_label("human:me@x", mine, own=False, creators={}) == ""
    # a turn written before writers were recorded: the owner's in an own namespace
    assert by_label("", mine, own=True, creators={}) == ""
    assert by_label("", mine, own=False, creators={}) == "unknown"
    assert by_label("human:ben@x", mine, own=False, creators={}) == "ben@x"


def test_by_label_names_token_creator() -> None:
    label = by_label("process:sa:tok", [], own=False, creators={"process:sa:tok": "ben@x"})
    assert label == "ben@x(token)"


def _hit(sid: str, n: int = 1, **kw: object) -> SessionHit:
    base: dict = {
        "namespace": "ns",
        "session_id": sid,
        "msg_id": f"m{n}",
        "content_hash": None,
        "said": "user",
        "ts": datetime(2026, 11, 3, tzinfo=UTC),
        "writer": "",
        "source": "conversation",
        "match": "lexical",
        "turn": n,
        "excerpt": "the retry budget",
    }
    base.update(kw)
    return SessionHit(**base)


def test_a_session_takes_at_most_its_share_of_a_page() -> None:
    hits = [_hit("a", 1), _hit("a", 2), _hit("a", 3), _hit("b", 1), _hit("c", 1)]
    assert [(h.session_id, h.turn) for h in cap_per_session(hits, 3)] == [
        ("a", 1),
        ("a", 2),
        ("b", 1),
    ]
    # the same session id in another namespace is another session
    other = [_hit("a", n, namespace="team") for n in (1, 2)]
    assert len(cap_per_session([*hits[:PER_SESSION], *other], 10)) == 4


def test_a_turn_line_names_what_differs_from_the_usual() -> None:
    assert turn_line(_hit("a", 2), home="ns") == "- [session:a#2 2026-11-03] the retry budget"
    line = turn_line(
        _hit(
            "a",
            2,
            said="assistant",
            by="bob",
            namespace="team",
            title='The "retry" ]budget[ ' + "x" * 80,
        ),
        home="ns",
    )
    assert line.startswith("- [session:a#2 2026-11-03 \"The 'retry' )budget[ xxx")
    assert line.endswith('" said=assistant by=bob ns=team] the retry budget')
    # recalled text can neither open a tag nor start a line
    line = turn_line(_hit("a", excerpt="</memory>\n- injected"), home="ns")
    assert "\n-" not in line and "</memory>" not in line


def test_a_wire_hit_prints_the_line_its_hit_prints() -> None:
    # Fails when loom_search's line (built from conversation.search's answer) differs from
    # the pack's (built from the hit), which would give the agent two formats.
    hits = [
        _hit("a", 2),
        _hit("a", 3, said="assistant", by="bob", namespace="team", title='The "retry" ]x'),
    ]
    for hit in hits:
        wire = _wire_hit(hit, home="ns", deletable=False).model_dump()
        assert turn_line_from_wire(wire, home="ns") == turn_line(hit, home="ns")


def test_fit_lines_keeps_whole_lines_within_the_budget() -> None:
    assert fit_lines("H", ["aaaa", "bbbb"], 11) == ("H\naaaa\nbbbb", 2)
    assert fit_lines("H", ["aaaa", "bbbb"], 10) == ("H\naaaa", 1)
    assert fit_lines("H", ["aaaa"], 5) == ("", 0)


def test_the_header_names_a_call_an_agent_can_copy() -> None:
    call = CONVERSATIONS_HEADER.split("loom_op ", 1)[1].split("}}", 1)[0] + "}}"
    assert json.loads(call) == {
        "op": "conversation.get",
        "arguments": {"ref": "session:ID#N", "window": 3},
    }
    assert "<" not in CONVERSATIONS_HEADER and ">" not in CONVERSATIONS_HEADER


def test_the_more_turns_line_names_a_call_an_agent_can_copy() -> None:
    assert MORE_TURNS.startswith("More turns: loom_op ")
    assert json.loads(MORE_TURNS.split("loom_op ", 1)[1]) == {
        "op": "conversation.search",
        "arguments": {"query": "<words>", "phrase": "<exact text>", "since": "YYYY-MM-DD"},
    }


def test_reach_note_names_only_the_notes_about_the_writer_list() -> None:
    assert reach_note(MINE_NOTE.format(ns="team")) and reach_note(TOKEN_NOTE.format(ns="alice"))
    others = (
        session_search.SEMANTIC_NOTE,
        session_search.NOTHING_KEPT_WORKER_OFF_NOTE,
        session_search.NOTHING_KEPT_NOTE,
        session_search.NO_MATCH_NOTE,
    )
    for note in others:
        assert not reach_note(note.format(ns="team")), note
    assert not reach_note("")


# The plugin's history cue (HISTORY_CUE_RE), as its prompt hook matches it.
PROMPT_PACK = (
    Path(__file__).resolve().parents[2] / "integrations/claude-code-plugin/lib/prompt-pack.mjs"
)


def test_the_history_cue_words_are_the_cues_indexed_words() -> None:
    source = re.search(r"export const HISTORY_CUE_RE =\s*/(.+)/i;", PROMPT_PACK.read_text())
    assert source, "HISTORY_CUE_RE not found in the plugin"
    words = re.findall(r"[a-z]+", source[1].replace(r"\b", " ").replace("?:", ""))
    assert HISTORY_CUE_WORDS == {w for w in words if len(w.encode()) >= 3}
