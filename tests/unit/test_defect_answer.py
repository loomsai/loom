"""A defect-shaped loom_search answers the defect — the draft
is the report without its question, Loom's quoted output is never a hit, and a
tracker verdict narrows the other sections."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from server.memory.app.loom_search import answer_first as af
from server.memory.app.loom_search import tracker_leg as tl
from server.memory.domain import fact_quality
from server.tracker.domain import defect_answer as da
from tests.unit._search_plan import held_back_text


@pytest.mark.parametrize(
    ("query", "report"),
    [
        (
            "Logical error: Bad cast from type DB::ColumnNullable to DB::ColumnString — already reported?",
            "Logical error: Bad cast from type DB::ColumnNullable to DB::ColumnString",
        ),
        (
            "Is this already reported? Code: 49. DB::Exception: LOGICAL_ERROR: Part intersects",
            "Code: 49. DB::Exception: LOGICAL_ERROR: Part intersects",
        ),
        (
            "Check the QA record before I file it: std::out_of_range in DB::ColumnLowCardinality::insertFrom",
            "std::out_of_range in DB::ColumnLowCardinality::insertFrom",
        ),
        (
            "Heap-use-after-free in DB::ReadBufferFromS3::nextImpl — already filed?",
            "Heap-use-after-free in DB::ReadBufferFromS3::nextImpl",
        ),
        (
            "Assertion failed in DB::IMergeTreeDataPart::checkConsistency — open issue for this?",
            "Assertion failed in DB::IMergeTreeDataPart::checkConsistency",
        ),
        # a clause that carries anything else stays; so does a real error word
        (
            "Logical error: x — is this a known issue? More text here",
            "Logical error: x — More text here",
        ),
        ("Duplicate column name in DB::Exception", "Duplicate column name in DB::Exception"),
    ],
)
def test_the_draft_is_the_report_without_its_question(query: str, report: str) -> None:
    assert da.strip_intent(query) == report


def test_the_defect_shape_titles_the_report_and_reads_error_names() -> None:
    shape = tl.defect_report_shape(
        "Logical error: Bad cast from type DB::ColumnNullable to DB::ColumnString — already reported?"
    )
    assert (
        shape
        and shape["title"]
        == "Logical error: Bad cast from type DB::ColumnNullable to DB::ColumnString"
    )
    # an ErrorCodes name, CamelCase or UPPER_SNAKE, is an error signal
    assert tl.defect_report_shape("IllegalTypeOfArgument in toStartOfInterval — already reported?")
    assert tl.defect_report_shape("ILLEGAL_TYPE_OF_ARGUMENT in toStartOfInterval — known issue?")
    # a plain CamelCase identifier is not
    assert tl.defect_report_shape("MergeTreeDataPart layout — already known?") is None


def _payload(tracker: bool = True) -> dict[str, Any]:
    p: dict[str, Any] = {
        "memory": {
            "results": [
                {
                    "memory_key": "chunk:a:1",
                    "source": "chunk",
                    "content_excerpt": "It returned:\n> loom-code-shunt: this GitHub search is answered by Loom's tracker record",
                },
                {
                    "memory_key": "m1",
                    "source": "fact",
                    "content_excerpt": "the fix landed in #1234",
                },
                {"memory_key": "m2", "source": "fact", "content_excerpt": "b"},
                {"memory_key": "m3", "source": "fact", "content_excerpt": "c"},
                {"memory_key": "m4", "source": "fact", "content_excerpt": "d"},
            ]
        },
        "knowledge": {
            "results": [
                {
                    "source_uri": "k-low",
                    "similarity": 0.38,
                    "content": "x" * 900,
                    "namespace": "other",
                },
                {
                    "source_uri": "k-high",
                    "similarity": 0.57,
                    "content": "y" * 900,
                    "namespace": "other",
                },
                {"source_uri": "k-high2", "similarity": 0.55, "content": "z", "namespace": "other"},
            ]
        },
        "profile": {"results": []},
        "conversations": {
            "results": [
                {"role": "assistant", "content_excerpt": "Two reproduced, unfiled bugs qualify"},
                {"role": "assistant", "content_excerpt": "# Loom memory primer — project: x"},
            ]
        },
    }
    if tracker:
        p["tracker"] = {"verdict": "none", "results": []}
    return p


def test_a_tracker_verdict_leads_and_the_other_sections_narrow() -> None:
    af.answer_first(p := _payload(), "jdoe")
    assert [h["memory_key"] for h in p["memory"]["results"]] == ["m1", "m2", "m3"]
    kn = p["knowledge"]["results"]
    assert [k["source_uri"] for k in kn] == ["k-low", "k-high", "k-high2"][1:2]
    assert (
        kn[0]["content"].endswith("…") and len(kn[0]["content"]) <= da.VERDICT_KNOWLEDGE_CHARS + 1
    )
    assert p["conversations"]["results"] == []
    assert p[af.HELD_BACK] == {
        "memory": {"loom_output": 1, "tracker_verdict_leads": 1},
        "knowledge": {"tracker_verdict_leads": 2},
        "conversations": {"loom_output": 1, "tracker_verdict_leads": 1},
    }
    assert "tracker verdict answers" in held_back_text(p)


def test_without_a_verdict_only_loom_output_goes() -> None:
    p = _payload(tracker=False)
    af.answer_first(p, "jdoe")
    assert [h["memory_key"] for h in p["memory"]["results"]] == ["m1", "m2", "m3", "m4"]
    assert len(p["knowledge"]["results"]) == 3 and len(p["conversations"]["results"]) == 1
    assert p[af.HELD_BACK] == {"memory": {"loom_output": 1}, "conversations": {"loom_output": 1}}
    assert (
        held_back_text(p) == " Withheld 1 memory, 1 conversations hit(s) quoting Loom's own output."
    )


@pytest.mark.parametrize(
    ("memory", "other", "note"),
    [
        (
            {"count": 3, "reason": "below_precision_floor"},
            ("conversations", {"count": 2, "reason": "loom_output"}),
            " Withheld 2 conversations hit(s) quoting Loom's own output."
            " Withheld 3 memory hit(s): too weak to be an answer (explain=true shows them).",
        ),
        (
            {"count": 4, "reason": "tracker_verdict_leads"},
            ("knowledge", {"count": 2, "reason": "tracker_verdict_leads"}),
            " Withheld 1 memory, 2 knowledge hit(s): the tracker verdict answers"
            " (explain=true shows them)."
            " Withheld 3 memory hit(s): too weak to be an answer (explain=true shows them).",
        ),
    ],
    ids=["beside_loom_output", "beside_a_verdict"],
)
def test_rows_below_the_floor_get_a_clause_of_their_own(
    memory: dict[str, Any], other: tuple[str, dict[str, Any]], note: str
) -> None:
    """Fails when the memory rows under the precision floor are named under the reason
    the other held-back hits share, as if they quoted Loom's output or the verdict had
    answered for them."""
    coverage = {
        "legs": [{"leg": "memory", "held_back": memory}, {"leg": other[0], "held_back": other[1]}],
        "trimmed": {"below_floor": 3},
    }
    assert af.held_back_note(coverage, {"results": []}) == note


def test_knowledge_hits_under_its_floor_are_not_named_memory_hits() -> None:
    """The trims sum the floors of both sections; the clause about weak memory hits
    counts the memory rows alone."""
    coverage = {
        "legs": [{"leg": "memory", "held_back": {"count": 3, "reason": "below_precision_floor"}}],
        "trimmed": {"below_floor": 5},
    }
    note = af.held_back_note(coverage, {"results": []}, {"below_floor_dropped": 2})
    assert note == " Withheld 3 memory hit(s): too weak to be an answer (explain=true shows them)."
    only_knowledge = {"legs": [], "trimmed": {"below_floor": 2}}
    assert af.held_back_note(only_knowledge, {"results": []}, {"below_floor_dropped": 2}) == ""


def test_a_hint_note_quoting_a_loom_refusal_stays() -> None:
    hint = {
        "memory_key": "hint:aa",
        "source": "fact",
        "content_excerpt": "Checkout notes\n- Loom test gate refuses a full pytest run; pass -x.",
    }
    p = {"memory": {"results": [hint, {**hint, "memory_key": "m1"}]}}
    assert da.drop_loom_output(p) == {"memory": 1} and p["memory"]["results"] == [hint]


def test_explain_keeps_everything() -> None:
    assert af.answer_first(p := _payload(), "jdoe", explain=True).row is None
    assert len(p["memory"]["results"]) == 5 and af.HELD_BACK not in p


@pytest.mark.parametrize(
    ("tracker", "would_withhold"),
    [
        (False, {"chunk:a:1", "m1", "m2", "m3", "m4", "weak", "chunk:3"}),
        (True, {"chunk:a:1", "m4", "home", "weak", "chunk:2", "chunk:3"}),
    ],
)
def test_explain_serves_every_row_unedited(
    monkeypatch: pytest.MonkeyPatch, tracker: bool, would_withhold: set[str]
) -> None:
    """The precision floor, the chunk cap, the Loom-output rule and a leading verdict (which
    clips a knowledge row) run on a copy: every section serves the rows it was given,
    unedited, and only the home fact that leads moves first."""
    from server.settings import settings

    monkeypatch.setattr(settings, "mcp_loom_search_precision_floor", 0.3)
    p = _payload(tracker)
    home = {"memory_key": "home", "namespace": "jdoe", "source": "fact", "similarity": 0.6}
    weak = {"memory_key": "weak", "namespace": "jdoe", "source": "fact", "similarity": 0.1}
    chunks = [
        {"memory_key": f"chunk:{i}", "namespace": "jdoe", "source": "chunk", "similarity": 0.59}
        for i in (2, 3)
    ]
    p["memory"]["results"] += [home, weak, *chunks]
    given = copy.deepcopy(p)
    lead = af.answer_first(p, "jdoe", explain=True)
    if not tracker:
        rows = given["memory"]["results"]
        given["memory"]["results"] = [rows[5], *rows[:5], *rows[6:]]
    assert p == given
    assert lead.row is (None if tracker else p["memory"]["results"][0])
    rows = p["memory"]["results"]
    assert {h["memory_key"] for h in rows if id(h) in lead.kept_by_explain} == would_withhold


def test_a_code_hook_refusal_is_loom_output() -> None:
    """The code hook's refusal, quoted back in a transcript, is Loom's own text."""
    from server.memory.domain.loom_output import is_loom_output

    assert is_loom_output(
        "Answered from the Loom code index at 40acec0 instead of running Read on server/main.py; "
        "this is the result, not an error."
    )


# The prefixes of the off-the-record switches' answers, notices, primer line and tool
# hold, and of the lines that report what a save kept.
SWITCH_MARKERS = (
    "Loom: off the record",
    "Loom: still off the record",
    "Loom: back on the record",
    "Loom: recall and file context skipped",
    "Loom: no-recall not applied",
    "is not a switch; nothing changed",
    "Off the record: not sent to Loom",
    "Loom could not record this durably",
    "so every session is off the record",
    "Loom switches:",
    "Keep the rest of a session out of Loom",
    "# Loom: asked not to save or recall something",
    "## Loom: needs attention",
    "Loom kept 1 memory from your save",
    "memories from your save: ",
    "Loom: nothing new to keep from your save",
    "wait for your review; other sessions see them",
    "waits for your review; other sessions see it",
    "Loom: your save is still being processed",
    "Loom: the save failed (",
    "Loom could not confirm what your save kept",
    "Loom, from your last",
    "Loom: saving this session's",
    "Loom: nothing to save",
    "Loom: session memory is off here",
    "Loom: save is not available in this client",
    'Loom kept: "',
    "Loom could not reach the server; nothing was kept",
    "Loom: a verbatim save holds at most",
    "Loom: that text looks like it holds a secret",
    "Loom: not kept: ",
    "Loom: this session continues ",
    "Loom: reopened ",
    "Loom: this session moves from ",
    "Loom: no workstream named ",
    "Loom: started workstream ",
    "Loom couldn't start ",
    "Loom couldn't look up or change workstreams",
    "can't look up or change workstreams",
    "Loom: closed ",
    "Loom: this session has no workstream",
    "Loom: this session already continues ",
    "Loom: workstreams need a newer",
    "Loom: still saving ",
    "Loom could not reach the server, so this session's workstream",
    "Loom workstream brief",
    "exists and is closed (last saved",
    "For separate work, pick another name",
    "Loom: open workstreams",
    "Loom: no open workstreams",
    "was saved from this branch; the user may type loom: work ",
    " ago. Type loom: work ",
    "This session continues workstream ",
    "This fork continues workstream ",
)


def test_loom_output_markers_are_real_plugin_strings() -> None:
    """Each marker is printed by the plugin or the server; a renamed prefix
    would silently stop the filter."""
    import pathlib

    root = pathlib.Path(__file__).resolve().parents[2]
    corpus = "".join(
        p.read_text(encoding="utf-8", errors="ignore")
        for base in (
            "integrations/claude-code-plugin/lib",
            "integrations/claude-code-plugin/hooks",
            "integrations/claude-code-plugin/bin",
            "server",
        )
        for p in (root / base).rglob("*")
        # the marker regex itself is not evidence a marker is printed
        if p.suffix in (".mjs", ".py") and p.name not in ("defect_answer.py", "loom_output.py")
    )
    for marker in (
        "loom-code-shunt:",
        "Answered from the Loom code index at ",
        "Loom test gate",
        "Loom validate gate:",
        "Loom task inbox:",
        "# Loom memory primer",
        "Loom recall for this prompt",
        "Test cost in this repository (measured in earlier sessions)",
        "Command conventions in this repository (counted in earlier sessions",
        "tracker record (",
        "has no likely duplicate in the tracker index",
        *SWITCH_MARKERS,
        "Loom already holds this as ",
        "; nothing new was kept.",
        "Claude Code auto memory note for this project sits beside Loom;",
        "Claude Code auto memory notes for this project sit beside Loom;",
        "Codex memory summary (all projects) sits beside Loom;",
        "Codex memory summaries (all projects) sit beside Loom;",
        "Claude Code auto memory was written although settings say off;",
        "Codex memories were written although settings say off;",
        "Loom: Claude Code auto memory keeps",
        "Loom: Claude Code auto memory was written",
        "Loom: Codex memories keep",
        "Loom: Codex memories were written",
        "session or branch note ended since",
        "session or branch notes ended since",
        "Ask the user whether to pin",
        "Offers: loom_op memory.user_corrections",
        "Loom counts user corrections",
        "Loom: you corrected the agent on",
        'from your recent sessions. Say "',
        'waiting for your review. Say "',
        # The review list's headers, as the script builds them
        'Loom has ${count(total, "suggestion")} from your recent sessions${showing}:',
        "1 memory from your recent sessions is waiting for review:",
        "memories from your recent sessions are waiting for review (oldest first${showing}):",
        ' and ${count(total, "suggestion")}${showing}:',
    ):
        assert marker in corpus, marker


@pytest.mark.parametrize(
    ("text", "junk"),
    [
        ("12 Claude Code auto memory notes for this project sit beside Loom; if asked", True),
        ("1 Codex memory summary (all projects) sits beside Loom; if asked", True),
        ("Codex memories were written although settings say off; if asked", True),
        ("[assistant] Loom kept 2 memories from your save: Use one header a line.", True),
        # A person's sentence that shares the line's short phrases stays evidence.
        ("[user] the sidecar sits beside Loom; it proxies writes", False),
        ("[user] the job ran although settings say off; check the loader", False),
        ("[user] load the memory from your save file before the test", False),
        ("[user] drop the memories from your save slot when it resets", False),
        ("[user] Loom could not reach the server from the CI runner", False),
        (
            "[assistant] Loom already holds this as said_use_final_1a2b3c4d; nothing new was kept.",
            True,
        ),
        ("[user] Loom already holds this as a decision, skip it", False),
        (
            '[assistant] Loom has 3 suggestions from your recent sessions. Say "review Loom memories".',
            True,
        ),
        (
            "[assistant] Loom has 2 memories and 1 suggestion waiting for your review. "
            'Say "review Loom memories".',
            True,
        ),
        ("[user] the PR is waiting for your review, then merge it", False),
        ("[assistant] Loom has 60 suggestions from your recent sessions (showing 50):", True),
        (
            "[assistant] 3 memories from your recent sessions are waiting for review "
            "(oldest first) and 1 suggestion:",
            True,
        ),
        (
            "[assistant] 12 memories from your recent sessions are waiting for review "
            "(oldest first, showing 10) and 60 suggestions (showing 50):",
            True,
        ),
        (
            "[assistant] 1 memory from your recent sessions is waiting for review and 2 suggestions:",
            True,
        ),
        ("[user] two suggestions from your recent sessions look wrong", False),
        ("[user] here are my suggestions from your recent sessions: rename the flag", False),
        ("[user] I have 3 comments and 2 suggestions: rename the flag first", False),
        ("[user] the PR is ready for review and 2 suggestions: drop the shim, rename it", False),
        ("[user] PR 12 (the ledger move) waits for review and 3 suggestions: see below", False),
    ],
)
def test_the_native_memory_and_save_lines_are_loom_output_and_a_like_sentence_is_not(
    text: str, junk: bool
) -> None:
    assert (fact_quality.chunk_junk_class(text) == "loom_output") is junk


@pytest.mark.parametrize("marker", SWITCH_MARKERS)
def test_a_switch_answer_quoted_back_is_loom_output(marker: str) -> None:
    payload = {"memory": {"results": [{"content_excerpt": f"[assistant] {marker} …"}]}}
    assert da.drop_loom_output(payload) == {"memory": 1}


@pytest.mark.parametrize(
    ("text", "junk"),
    [
        (
            "Loom: workstream ledger-move was saved from this branch; the user may type "
            "loom: work ledger-move to continue it.",
            True,
        ),
        (
            "[assistant] Workstream ledger-move was saved from this branch 2 days ago. "
            "Type loom: work ledger-move to continue it.",
            True,
        ),
        ("[assistant] This session continues workstream ledger-move.", True),
        # A person's sentence that shares the lines' phrases stays evidence.
        ("[user] the fixture was saved from this branch before the rebase", False),
        ("[user] PR 812 continues workstream ledger-move", False),
    ],
)
def test_the_workstream_start_lines_are_loom_output_and_a_like_sentence_is_not(
    text: str, junk: bool
) -> None:
    assert (fact_quality.chunk_junk_class(text) == "loom_output") is junk


def test_a_relayed_workstream_list_is_loom_output() -> None:
    """Under Codex the agent relays `loom: work`'s lines whole: its head marks the chunk,
    though the lines after it carry no marker of their own."""
    chunk = (
        "[assistant] Loom: open workstreams, most recently saved first. Type loom: work "
        "<name> to continue one.\nledger-move · main (2 branches) · alice · 2 days ago · "
        "Move ledger rows to the new table\npricing-question · 3 hours ago"
    )
    assert fact_quality.chunk_junk_class(chunk) == "loom_output"
    assert da.drop_loom_output({"conversations": {"results": [{"content": chunk}]}}) == {
        "conversations": 1
    }


def test_a_reply_that_relays_a_switch_answer_is_dropped_with_its_answer() -> None:
    """Under Codex, and in the skill form under Claude Code, the agent starts its reply to
    `loom: no-recall fix the bug` with the switch's answer, and the plugin sends the reply
    as written. Pins what the coding-session control page says: search drops the chunk
    and the hit, the answer to the prompt included."""
    chunk = (
        "[user] fix the bug [assistant] Loom: recall and file context skipped for this "
        "prompt; memories shown earlier stay in context. The bug is an off-by-one in the "
        "page cursor: it skips the last row of each page."
    )
    assert fact_quality.chunk_junk_class(chunk) == "loom_output"
    assert da.drop_loom_output({"conversations": {"results": [{"content": chunk}]}}) == {
        "conversations": 1
    }


@pytest.mark.parametrize(
    "marker",
    [
        "has no likely duplicate in the tracker index",
        "no likely duplicate in the indexed records",
    ],
)
def test_tracker_output_from_the_plugin_and_server_is_withheld(marker: str) -> None:
    payload = {"memory": {"results": [{"content_excerpt": f"tracker record: {marker}"}]}}
    assert da.drop_loom_output(payload) == {"memory": 1}
    assert payload["memory"]["results"] == []


@pytest.mark.parametrize(
    "line",
    [
        "Test cost in this repository (measured in earlier sessions): a whole run of "
        "tests/test_big.py collects about 8000 cases and takes about 140 s.",
        "Command conventions in this repository (counted in earlier sessions, from the first "
        "that added the flag): of the 5 sessions that ran mypy, 3 first ran it without --no-incremental",
    ],
)
def test_a_row_line_of_a_bug_report_quoted_back_is_withheld(line: str) -> None:
    payload = {"memory": {"results": [{"content_excerpt": line}]}}
    assert da.drop_loom_output(payload) == {"memory": 1}
    assert payload["memory"]["results"] == []


def test_list_mine_over_mcp_names_only_what_differs() -> None:
    from server.transport.lean_results import lean_memberships

    rows = [
        {
            "namespace": "jdoe",
            "role": "admin",
            "status": "active",
            "visibility": "private",
            "kind": "memory",
            "description": "",
            "joined_at": "2026-09-01T10:00:00",
            "is_new": False,
            "inherited": False,
            "in_sessions": False,
        },
        {
            "namespace": "code-loom",
            "role": "admin",
            "status": "active",
            "visibility": "private",
            "kind": "code",
            "description": "Code index of ClickHouse/loom @ main (read-only reference data)",
            "joined_at": "2026-09-17T15:17:07",
            "is_new": True,
            "inherited": False,
            "in_sessions": None,
        },
        {
            "namespace": "x",
            "role": "viewer",
            "status": "pending",
            "visibility": "public",
            "kind": "memory",
            "description": "d" * 200,
            "joined_at": None,
            "is_new": False,
            "inherited": True,
        },
    ]
    out = lean_memberships({"rows": rows})["rows"]
    assert out[0] == {
        "namespace": "jdoe",
        "role": "admin",
        "description": "",
        "joined_at": "2026-09-01",
        # A namespace the caller did not take up says so; an unjudged row says nothing.
        "in_sessions": False,
    }
    assert out[1] == {
        "namespace": "code-loom",
        "role": "admin",
        "kind": "code",
        "description": "ClickHouse/loom @ main",
        "joined_at": "2026-09-17",
        "is_new": True,
    }
    assert (
        out[2]["status"] == "pending"
        and out[2]["inherited"] is True
        and out[2]["visibility"] == "public"
    )
    assert len(out[2]["description"]) == 81
