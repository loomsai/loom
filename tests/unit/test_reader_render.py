"""memory.search(render="reader") returns the hits the way memory.ask reads
them: dated, keyed, typed, in question order, plus the
synthesizer's instructions. Pure; CH-free."""

from __future__ import annotations

from typing import Any

from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput
from server.memory.app.ask.prompts import _SYNTH_SYSTEM
from server.memory.app.ask.reader_render import (
    READER_ABSTAIN_TEXT,
    reader_instructions,
    render_reader_block,
)
from server.memory.domain import code_change

_HITS = [
    {
        "memory_key": "b_recent",
        "memory_type": "semantic",
        "content_excerpt": "Moved to Lisbon.",
        "valid_at": "2026-03-02T00:00:00",
        "created_at": "2026-03-02T10:00:00",
    },
    {
        "memory_key": "a_old",
        "memory_type": "semantic",
        "content_excerpt": "Lived in Porto.",
        "temporal_anchor": "2024-06-15T00:00:00",
        "created_at": "2026-03-01T10:00:00",
    },
    {"memory_key": "c_undated", "memory_type": "", "content_excerpt": "Likes espresso."},
]


def test_block_labels_date_key_and_type_and_keeps_rank_order_by_default() -> None:
    block = render_reader_block(_HITS, "what does the user like?")
    paras = block.split("\n\n")
    assert paras[0] == "[2026-03-02] [b_recent] (semantic) Moved to Lisbon."
    assert paras[1] == "[2024-06-15] [a_old] (semantic) Lived in Porto."
    assert paras[2] == "[undated] [c_undated] (memory) Likes espresso."


def test_a_line_says_how_to_use_its_memory_after_its_key() -> None:
    """The use note sits before the type: the excerpt follows the type and the code note,
    and a row served short still ends its paragraph with the call that reads the rest."""
    from server.memory.domain.cut_mark import cut_mark

    mark = cut_mark("memory.get")
    hit = {
        "memory_key": "k",
        "memory_type": "semantic",
        "content_excerpt": f"Lived in Porto.{mark}",
        "code_state": "fresh",
        "use_guidance": {"next_step": "validate_lead"},
    }
    line = "[undated] [k] [use: validate_lead] (semantic) (code_state=fresh) Lived in Porto."
    assert render_reader_block([hit]) == f"{_INDEXED}\n\n{line}{mark}"
    assert render_reader_block([hit | {"use_guidance": None}]) == (
        f"{_INDEXED}\n\n[undated] [k] (semantic) (code_state=fresh) Lived in Porto.{mark}"
    )


def test_temporal_question_orders_chronologically_with_undated_last() -> None:
    block = render_reader_block(_HITS, "when did the user move?")
    keys = [p.split("] [")[1].split("]")[0] for p in block.split("\n\n")]
    assert keys == ["a_old", "b_recent", "c_undated"]


def test_event_date_beats_valid_at_and_turn_time_is_kept() -> None:
    h = [
        {
            "memory_key": "k",
            "content_excerpt": "x",
            "temporal_anchor": "2023-07-13T09:09:00",
            "valid_at": "2023-07-13T00:00:00",
        }
    ]
    assert render_reader_block(h).startswith("[2023-07-13 09:09] [k]")
    assert render_reader_block([]) == ""


def _code_hit(key: str, **code: Any) -> dict[str, Any]:
    return {"memory_key": key, "memory_type": "semantic", "content_excerpt": "x", **code}


# what a block says once when a hit it serves holds a link
_INDEXED = code_change.compared(["fresh"])


def test_a_line_whose_code_changed_or_went_names_the_state_and_its_commit() -> None:
    block = render_reader_block(
        [
            _code_hit("a", code_state="changed", code_changed_since="c0ffee" * 7),
            _code_hit("b", code_state="unresolved"),
            _code_hit("c", code_state="missing", code_changed_since="dead" * 10),
        ]
    )
    assert block.split("\n\n") == [
        _INDEXED,
        "[undated] [a] (semantic) (code_state=changed) (its code changed since it was written,"
        " commit c0ffeec0ffee: check before relying on it) x",
        "[undated] [b] (semantic) (code_state=unresolved) (its code was renamed or removed and"
        " could not be followed: check it) x",
        "[undated] [c] (semantic) (code_state=missing) (the code it is about is gone, commit"
        " deaddeaddead: check before relying on it) x",
    ]


def test_a_line_that_names_code_says_its_state_its_anchor_commit_and_its_write_day() -> None:
    for code in ({}, {"code_state": ""}):
        assert render_reader_block([_code_hit("k", **code)]) == "[undated] [k] (semantic) x"
    # the day in the note is the write day, whatever date the line opens with
    anchored = {"code_rev": "ba5e" * 10, "created_at": "2026-04-01T08:00:00"}
    dated = {"temporal_anchor": "2026-03-02T00:00:00"}
    for code, said in (
        (
            {"code_state": "fresh", **anchored},
            "[2026-04-01 08:00] [k] (semantic) (code_state=fresh rev=ba5eba5eba5e"
            " written=2026-04-01) x",
        ),
        # a commit beside a state no note names is never printed
        (
            {"code_state": "moved", "code_changed_since": "c0ffee" * 7, **anchored, **dated},
            "[2026-03-02] [k] (semantic) (code_state=moved rev=ba5eba5eba5e written=2026-04-01) x",
        ),
    ):
        # a linked hit's state and commit are the index's, which the block says once
        assert render_reader_block([_code_hit("k", **code)]) == f"{_INDEXED}\n\n{said}"


def test_an_unlinked_line_says_so_once_and_keeps_the_text_it_was_written_with() -> None:
    text = "The cause is in Printable (src/core/print_helpers.py:8), fixed at lines 940-944."
    unlinked = _code_hit("u", code_state="unlinked", content_excerpt=text)
    fresh = _code_hit("f", code_state="fresh", content_excerpt=text)
    assert render_reader_block([unlinked, unlinked | {"memory_key": "v"}]).split("\n\n") == [
        code_change.compared(["unlinked"]),
        f"[undated] [u] (semantic) (code_state=unlinked) {text}",
        f"[undated] [v] (semantic) (code_state=unlinked) {text}",
    ]
    assert render_reader_block([unlinked, fresh]).split("\n\n") == [
        code_change.compared(["unlinked", "fresh"]),
        f"[undated] [u] (semantic) (code_state=unlinked) {text}",
        f"[undated] [f] (semantic) (code_state=fresh) {text}",
    ]


def test_a_line_whose_code_moved_names_where_it_is_now() -> None:
    link = {
        "code_namespace": "code-a",
        "path": "src/reader.py",
        "symbol": "reader::load_rows",
        "start_line": 12,
        "end_line": 40,
        "state": "moved",
        "was_path": "src/reader.py",
        "was_symbol": "reader::fetch_rows",
    }
    now = "`reader::fetch_rows` is now `reader::load_rows` at src/reader.py:12-40"
    block = render_reader_block(
        [
            _code_hit("a", code_state="moved", code_moved=[link]),
            _code_hit(
                "b", code_state="changed", code_changed_since="c0ffee" * 7, code_moved=[link]
            ),
            # re-anchored by the `revise` policy: fresh, and its text still says the old name
            _code_hit("c", code_state="fresh", code_moved=[link]),
        ]
    )
    assert block.split("\n\n") == [
        _INDEXED,
        f"[undated] [a] (semantic) (code_state=moved) (code moved: {now}) x",
        "[undated] [b] (semantic) (code_state=changed) (its code changed since it was written,"
        f" commit c0ffeec0ffee: check before relying on it; {now}) x",
        f"[undated] [c] (semantic) (code_state=fresh) (code moved: {now}) x",
    ]


def test_a_hit_model_renders_its_relocated_links_as_a_wire_dict_does() -> None:
    from server.memory.api.models_crud import CodeLink
    from server.memory.api.models_search import _MemorySearchHit

    link = CodeLink(
        code_namespace="code-a",
        path="src/io.py",
        symbol="reader::fetch_rows",
        start_line=3,
        end_line=9,
        state="moved",
        was_path="src/reader.py",
        was_symbol="reader::fetch_rows",
    )
    hit = _MemorySearchHit(
        memory_key="k",
        memory_type="semantic",
        content_excerpt="x",
        distance=0.0,
        similarity=1.0,
        code_state="moved",
        code_moved=[link],
    )
    line = (
        f"{_INDEXED}\n\n[undated] [k] (semantic) (code_state=moved)"
        " (code moved: `reader::fetch_rows` is now at src/io.py:3-9) x"
    )
    assert render_reader_block([hit]) == line
    assert render_reader_block([hit.model_dump()]) == line


def test_instructions_are_the_synthesizer_prompt_and_fields_exist() -> None:
    assert reader_instructions().startswith(_SYNTH_SYSTEM)
    assert reader_instructions().endswith(READER_ABSTAIN_TEXT)
    assert (
        MemorySearchInput(org="o", namespace="n", agent="a", query="q", render="reader").render
        == "reader"
    )
    out = MemorySearchOutput(results=[], embedding_model="e")
    assert out.reader_block == "" and out.reader_instructions == ""


def _definition(key: str, text: str, others: list[str], **detail: Any) -> dict[str, Any]:
    """A definition hit whose dispute object lists `others`, as `memory.search` serves it."""
    return {
        "memory_key": key,
        "memory_type": "definition",
        "content_excerpt": text,
        "created_at": "2026-03-02T10:00:00",
        "use_guidance": {
            "next_step": "clarify_dispute",
            "definition_dispute": {
                "state": "suspected",
                "names": ["active user"],
                "applies_to": {},
                "others": [
                    {"memory_key": other, "actor": "agent:b", "applies_to": {}, "body": "ninety"}
                    for other in others
                ],
                "incomplete": False,
                **detail,
            },
        },
    }


def test_an_incomplete_dispute_ends_its_last_printed_definition_with_the_note() -> None:
    """Fails when a name with more definitions than its dispute object lists prints the
    listed ones and nothing says that it may not show them all, when the note is
    printed more than once for the definitions that share a key, when it is printed
    and no line names the read that lists every claim, and when a complete dispute or
    one whose definitions both stand prints it."""
    from server.memory.domain.context_layout import DISPUTE_READ, DISPUTE_UNSHOWN

    listed = ["definition/b", "definition/c", "definition/d"]
    whole = render_reader_block([_definition("definition/a", "thirty", listed)], "q")
    assert DISPUTE_UNSHOWN not in whole and len(whole.splitlines()) == 4
    cut = render_reader_block([_definition("definition/a", "thirty", listed, incomplete=True)], "q")
    assert cut == whole + DISPUTE_UNSHOWN
    for standing in ("alternatives", "allowed"):
        hit = _definition("definition/a", "thirty", listed, incomplete=True, state=standing)
        assert DISPUTE_UNSHOWN not in render_reader_block([hit], "q")
    # Every listed definition is a hit: no item is printed, so the paragraph of the
    # later hit ends with the read no line named yet, then the note.
    hits = [
        _definition("definition/a", "thirty", ["definition/b"], incomplete=True),
        _definition("definition/b", "ninety", ["definition/a"], incomplete=True),
    ]
    first, last = render_reader_block(hits, "q").split("\n\n")
    assert DISPUTE_UNSHOWN not in first and DISPUTE_READ not in first
    assert last.endswith(f"ninety{DISPUTE_READ}{DISPUTE_UNSHOWN}")
    assert last.count(DISPUTE_READ) == 1 and last.count(DISPUTE_UNSHOWN) == 1


def test_an_undecided_hit_is_labelled_under_the_legend() -> None:
    from server.memory.domain import served_label

    guidance = {"next_step": "validate_lead"}
    hits = [
        {
            "memory_key": "ci_cache_redis_sidecar",
            "memory_type": "decision",
            "content_excerpt": "Move CI caching to a Redis sidecar — floated by the assistant",
            "created_at": "2026-12-09",
            "stage": "undecided",
            "said_by": "assistant",
            "use_guidance": guidance,
        },
        {
            "memory_key": "pinned_idea",
            "memory_type": "decision",
            "content_excerpt": "Pin exact versions — floated by the assistant",
            "created_at": "2026-12-08",
            "stage": "decided",
            "use_guidance": guidance,
        },
    ]
    block = render_reader_block(hits)
    parts = block.split("\n\n")
    assert parts[0] == served_label.legend(["(undecided, said=assistant)"])
    # a step beside the label would be a second instruction on the line
    assert parts[1] == (
        "[2026-12-09] [ci_cache_redis_sidecar] (decision) (undecided, said=assistant) "
        "Move CI caching to a Redis sidecar — floated by the assistant"
    )
    # a decided row prints the option alone, with its step
    assert (
        parts[2] == "[2026-12-08] [pinned_idea] [use: validate_lead] (decision) Pin exact versions"
    )
    assert served_label.legend([]) == "" and "undecided" not in render_reader_block(hits[1:])


def test_teammate_marked_hit_names_writer_and_clause(monkeypatch: Any) -> None:
    """Fails when the reader block serves a teammate's out-of-date hit as the caller's to
    fix: with sign-in its paragraph names its writer before the label and the legend says
    a line with `by=` is a teammate's; the caller's own marked hit prints neither."""
    from server.memory.domain import served_label
    from server.settings import settings
    from tests.unit.test_loom_search_mcp_render import _marked_hits

    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "identity_provider", "gateway")
    paras = render_reader_block(_marked_hits()).split("\n\n")
    assert paras[1] == f"{served_label.OUT_OF_DATE_PART}{served_label.OTHERS_CLAUSE}."
    assert paras[2:] == [
        "[2026-03-02 10:00] [auth] (semantic) by=human:ana (out of date: PR #12 merged"
        " 2026-12-09) Auth refactor waits on PR #12.",
        "[2026-03-02 10:00] [login] (semantic) (out of date: issue #7 closed 2026-12-08)"
        " Login is flaky until issue #7 is fixed.",
    ]
    # the caller's own marked hit alone: the label and the legend, no writer and no clause
    paras = render_reader_block(_marked_hits(teammate=False)).split("\n\n")
    assert paras == [
        f"{served_label.OUT_OF_DATE_PART}.",
        "[2026-03-02 10:00] [login] (semantic) (out of date: issue #7 closed 2026-12-08)"
        " Login is flaky until issue #7 is fixed.",
    ]
