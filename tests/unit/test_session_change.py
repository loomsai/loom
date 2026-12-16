"""A session capture's fact that states code as it was before a change its session made
says so, and names the commit that holds the change when the capture's client did."""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import context_pack, fix_records, pipeline_state
from server.memory.domain import excerpt, fix_record, session_change
from server.memory.domain.evidence_pack import EvidenceItem, pack_evidence
from server.memory.domain.extraction_prompts import _CODING_SESSION_SYSTEM_PROMPT

_COMMIT = "0123456789abcdef0123456789abcdef01234567"
_CAUSE = "`Index.rename_back` in src/schema/operations.py is a no-op for an unnamed index."
_RECORD = (
    "`load` in src/reader.py dropped the last row. Fixed in `load` in src/reader.py. "
    "Tests passed after the change: `pytest -q`."
)


def _edit(path: str) -> dict[str, Any]:
    asked = json.dumps({"file_path": path, "old_string": "a", "new_string": "b"})
    narrative = f'[file_edit] tool=Edit\ninput: {asked}\noutput: {{"type": "update"}}'
    return {"kind": "file_edit", "narrative": narrative, "file_paths": [path]}


def _run(output: str) -> dict[str, Any]:
    asked = json.dumps({"command": "python -m pytest tests -q"})
    shown = json.dumps({"stdout": output, "stderr": ""})
    narrative = f"[command_run] tool=Bash\ninput: {asked}\noutput: {shown}"
    return {"kind": "command_run", "narrative": narrative, "file_paths": []}


def test_a_sessions_changes_are_its_edited_files_that_are_no_test_passing_run_or_not() -> None:
    steps = [
        _edit("/work/repo/src/schema/operations.py"),
        _edit("/work/repo/tests/schema/test_operations.py"),
        _run("F.\n1 failed, 1 passed in 0.04s"),
    ]
    # No run passed, so the session has no fix record, and it still changed the file.
    assert fix_record.session_activity(steps) is None
    assert fix_record.session_changes(steps) == ("/work/repo/src/schema/operations.py",)
    # What the client found changed in the checkout is read instead of the edit calls.
    at = datetime(2026, 1, 2, 3, 4, 5)
    changed = [fix_record.Change("src/reader.py", at), fix_record.Change("tests/test_r.py", at)]
    assert fix_record.session_changes(steps, changed) == ("src/reader.py",)
    assert fix_record.session_changes([], []) == ()


def test_a_fact_is_marked_by_what_it_claims_where_its_session_changed_the_file() -> None:
    changed = ("/work/repo/src/schema/operations.py",)
    facts = [
        # The extractor tagged the cause: the session's edits made it untrue.
        {"key": "cause", "value": _CAUSE, "tags": ["code", session_change.TAG, "bug"]},
        # What has to change together holds after the change too, in the same file.
        {"key": "relation", "value": _CAUSE, "tags": ["code"]},
        {"key": "fix", "value": _CAUSE, "tags": ["fix-record", "code"]},
        # Tagged, and no tool call shows a change to the file its text names. A turn it
        # cites names the changed file, so its `files` hold that one too.
        {
            "key": "elsewhere",
            "value": "`save` in src/other.py never flushes.",
            "tags": [session_change.TAG],
            "files": ["src/other.py", "src/schema/operations.py"],
        },
        {
            "key": "rule",
            "value": "Changelog entries only for visible changes.",
            "tags": ["preference"],
        },
    ]
    marked = session_change.mark(facts, changed)
    assert [f["tags"] for f in marked] == [
        ["code", "bug", session_change.TAG],
        ["code"],
        ["fix-record", "code", session_change.TAG],
        [],
        ["preference"],
    ]
    # The commit the capture named rides beside the mark, on the marked facts alone.
    named = session_change.mark(facts, changed, _COMMIT)
    assert named[0]["tags"] == ["code", "bug", session_change.TAG, f"change:{_COMMIT}"]
    assert [f["tags"] for f in named[1::2]] == [["code"], []]
    # Marking what is marked changes nothing, and a session that changed no file marks none.
    assert session_change.mark(named, changed, _COMMIT) == named
    assert [f["tags"] for f in session_change.mark(facts, ())][::2] == [
        ["code", "bug"],
        ["fix-record", "code"],
        ["preference"],
    ]
    assert facts[0]["tags"] == ["code", session_change.TAG, "bug"], "its input is left as it was"


def test_a_fact_that_names_the_changed_file_as_the_edit_tool_was_given_it_is_marked() -> None:
    def tags(value: str, changed: tuple[str, ...]) -> list[str]:
        fact = {"key": "cause", "value": value, "tags": [session_change.TAG]}
        return session_change.mark([fact], changed)[0]["tags"]

    at = datetime(2026, 1, 2, 3, 4, 5)
    edited = "/work/repo/src/schema/operations.py"
    steps = [_edit(edited), _edit("/work/repo/tests/schema/test_operations.py")]
    # The extractor wrote the path as the edit tool was given it.
    rooted = f"`Index.rename_back` in {edited} is a no-op."
    # The edit tool's calls alone, and the client's list: a file it found changed is
    # listed as the tool was given it.
    assert tags(rooted, fix_record.session_changes(steps)) == [session_change.TAG]
    listed = [fix_record.Change("src/schema/operations.py", at)]
    assert fix_record.session_changes(steps, listed) == (edited,)
    assert tags(rooted, (edited,)) == [session_change.TAG]
    # The relative path still names it, and so does the path at the end of a sentence
    # or with a line number.
    assert tags("`Index.rename_back` in src/schema/operations.py is a no-op.", (edited,))
    assert tags(f"The no-op is in {edited}.", (edited,))
    assert tags(f"See {edited}:120.", (edited,))
    # A file of the same name in another folder is another file. A command wrote
    # operations.py at the checkout's root, and the edited file is as it was at the end:
    # the root-level file stays relative, and the path further down names no change.
    reader = fix_record.Change("src/reader.py", at)
    elsewhere = [*steps, _edit("/work/repo/src/reader.py")]
    root_level = fix_record.session_changes(
        elsewhere, [fix_record.Change("operations.py", at), reader]
    )
    assert root_level == ("operations.py", "/work/repo/src/reader.py")
    assert tags(rooted, root_level) == []
    assert tags("`rename_back` in operations.py is a no-op.", root_level) == [session_change.TAG]
    # Both changed, one by a command and one by the edit tool: each is listed as itself.
    both = fix_record.session_changes(steps, [fix_record.Change("operations.py", at), *listed])
    assert both == ("operations.py", edited)
    assert tags(rooted, both) == [session_change.TAG]
    assert tags("`rename_back` in /work/repo/operations.py is a no-op.", both) == []
    # Of two edited files that end alike, the one under the checkout is the client's.
    vendored = [_edit("/work/repo/vendor/src/schema/operations.py"), *steps]
    assert fix_record.session_changes(vendored, listed) == (edited,)
    # No edit call names a listed file where it is: the server does not know where the
    # checkout is, and the file a command wrote is not read as an edited one of its name.
    assert fix_record.session_changes([], listed) == ("src/schema/operations.py",)
    command = [fix_record.Change("operations.py", at)]
    assert fix_record.session_changes(elsewhere, command) == ("operations.py",)
    # A changed file no edit call names is compared by its relative path alone.
    assert tags(rooted, ("src/schema/operations.py",)) == []
    assert tags(rooted, ("/work/repo/src/schema/models.py",)) == []
    assert tags("`pop` in ~/repo/src/schema/operations.py is a no-op.", (edited,)) == []
    assert tags(f"See https://example.com{edited}.", (edited,)) == []


def test_the_extractor_is_asked_for_the_tag_and_a_refused_records_cause_keeps_it() -> None:
    assert f'carries "{session_change.TAG}"' in _CODING_SESSION_SYSTEM_PROMPT
    # The example's fact holds after its session's edit, and carries no such tag.
    example = _CODING_SESSION_SYSTEM_PROMPT.partition("The example's fact in this schema:")[2]
    assert session_change.TAG not in example
    # No passing run bears the record out: it is not written, and its cause stays.
    (cause,), _ = fix_record.settle([{"key": "k", "value": _RECORD, "tags": ["fix-record"]}], None)
    assert cause["value"] == "`load` in src/reader.py dropped the last row."
    assert cause["tags"] == [session_change.TAG]


def test_a_read_names_the_commit_that_holds_the_change_or_says_it_is_unknown() -> None:
    marked = ["code", session_change.TAG]
    assert session_change.changed_in(["code", f"change:{_COMMIT}"]) == "", "no session change"
    assert session_change.changed_in(marked) == session_change.UNKNOWN
    assert session_change.changed_in([*marked, f"change:{_COMMIT}"]) == _COMMIT
    # A tag is a caller's text: one that is no full commit id names no commit.
    for odd in ("change:", "change:HEAD", "change:0123456", f"change:{_COMMIT} x"):
        assert session_change.commit_of([odd]) == ""
    assert session_change.label(_COMMIT) == " changed_in=0123456789ab"
    assert session_change.label(session_change.UNKNOWN) == " changed_in=unknown"
    assert session_change.label("") == ""


def test_a_reply_lists_a_marked_records_commit_and_a_fix_records_fixed_in_clause() -> None:
    tags = ["code", session_change.TAG, f"change:{_COMMIT}"]
    assert session_change.served(["code"], _CAUSE) is None
    assert session_change.served(tags, _CAUSE) == {"commit": _COMMIT, "fixed": ""}
    record = ["fix-record", session_change.TAG]
    assert session_change.served(record, _RECORD) == {
        "commit": "",
        "fixed": "Fixed in `load` in src/reader.py. Tests passed after the change: `pytest -q`.",
    }
    # Stored text goes into a prompt: it is escaped as the record's line is.
    angled = "`load` read <eof>. Fixed in `load<T>` in src/reader.py."
    assert session_change.served(record, angled) == {
        "commit": "",
        "fixed": "Fixed in `load&lt;T&gt;` in src/reader.py.",
    }
    # An excerpt that does not hold the whole value, or a value without the clause: the
    # record is stated as its line shows it, never left with nothing to state.
    for value in (None, "`load` dropped the last row."):
        assert session_change.served(record, value, '"`load` <cut')["fixed"] == '"`load` &lt;cut'
    # The clause starts at the last "Fixed in": a cause may hold the phrase too.
    again = "A regression of the bug fixed in `a`. Fixed in `b` in src/b.py."
    assert fix_record.fixed_clause(again) == "Fixed in `b` in src/b.py."
    assert fix_record.fixed_clause(_CAUSE) == ""


def test_a_line_carries_the_label_and_the_list_says_once_what_it_means() -> None:
    items = [
        EvidenceItem("memory:ns/cause", _CAUSE, score=0.9, changed_in=_COMMIT),
        EvidenceItem("memory:ns/other", "x", score=0.8, changed_in=session_change.UNKNOWN),
        EvidenceItem("memory:ns/rule", "Changelog entries only for visible changes.", score=0.7),
    ]
    packed = pack_evidence(items, char_budget=2000)
    lines = packed.rendered.splitlines()
    assert lines[0] == f"{session_change.NOTE}."
    assert lines[1].startswith("- [memory:ns/cause changed_in=0123456789ab] ")
    assert lines[2].startswith("- [memory:ns/other changed_in=unknown] ")
    assert lines[3].startswith("- [memory:ns/rule] ")
    assert packed.rendered.count(session_change.NOTE) == 1
    # No marked line, no sentence.
    assert session_change.NOTE not in pack_evidence(items[2:], char_budget=2000).rendered
    # The sentence is inside the budget: a marked line that fits only without it is left out.
    alone = "- [memory:ns/cause changed_in=0123456789ab] " + _CAUSE
    tight = pack_evidence(items[:1], char_budget=len(alone) + 10)
    assert tight.citations == [] and tight.truncated is True


def _capture(session_id: str = "s-1") -> pipeline_state.WorkflowState:
    return pipeline_state.WorkflowState(
        org="o", namespace="n", agent="a", user_id="-", session_id=session_id
    )


@pytest.mark.asyncio
async def test_a_capture_marks_its_facts_about_the_files_its_session_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _steps(state: pipeline_state.WorkflowState) -> list[dict[str, Any]]:
        return [_edit("/repo/src/reader.py"), _run("1 failed in 0.04s")]

    monkeypatch.setattr(fix_records, "session_steps", _steps)
    state = _capture()
    tagged = ["code", session_change.TAG]
    state.extracted_facts = [
        {"key": "cause", "value": "`load` in src/reader.py drops the last row.", "tags": tagged},
        {
            "key": "invariant",
            "value": "`load` in src/reader.py reads in batches.",
            "tags": ["code"],
        },
        # As the pipeline hands it over: `files` hold the paths of the turns the fact
        # cites, the changed file among them, and its own text names another.
        {
            "key": "other",
            "value": "`save` in src/writer.py never flushes.",
            "tags": tagged,
            "files": ["src/writer.py", "src/reader.py"],
        },
    ]
    # No run passed: no fix record is asked for, and the changed file is still known.
    assert await fix_records.activity_of(state) is None
    assert state.session_changes == ("/repo/src/reader.py",)
    # The capture's client named the commit that holds the change, beside its other tags.
    state.extra_tags = ["source:claude-code", f"change:{_COMMIT}", "change:log"]
    await fix_records.settle(state, None, [])
    assert [f["tags"] for f in state.extracted_facts] == [
        ["code", session_change.TAG, f"change:{_COMMIT}"],
        # A fact about the changed file that still holds, and one whose text names a
        # file the session did not change: neither is marked.
        ["code"],
        ["code"],
    ]
    # Only the marked fact carries the commit: it is no longer a tag of every fact.
    assert state.extra_tags == ["source:claude-code", "change:log"]
    # A capture that names no session has none to read.
    nameless = _capture("-")
    assert await fix_records.activity_of(nameless) is None and nameless.session_changes == ()


def test_the_memories_section_lists_the_session_changes_of_the_records_it_serves() -> None:
    def hit(key: str, text: str) -> SimpleNamespace:
        # The excerpt as a write stores it.
        stored = excerpt.build_excerpt(json.dumps(text), memory_key=key)
        return SimpleNamespace(memory_key=key, content_excerpt=stored)

    marked = ("code", session_change.TAG, f"change:{_COMMIT}")
    served = [
        ("memory:n/cause", hit("cause", _CAUSE), marked),
        ("memory:n/fix", hit("fix", _RECORD), ("fix-record", *marked)),
        ("memory:n/rule", hit("rule", "A rule."), ("preference",)),
    ]
    assert context_pack._session_changes(served) == {
        "session_changes": {
            "memory:n/cause": {"commit": _COMMIT, "fixed": ""},
            "memory:n/fix": {
                "commit": _COMMIT,
                "fixed": "Fixed in `load` in src/reader.py. "
                "Tests passed after the change: `pytest -q`.",
            },
        }
    }
    # Nothing to list: the key is absent, and the section's meta is as it was.
    assert context_pack._session_changes(served[2:]) == {}
    # A record longer than an excerpt: the excerpt is cut inside the clause or before
    # it, and the record is stated as its line shows it, not as a cut or missing clause.
    for long in (_RECORD + " `pytest <a>`" * 200, "x" * excerpt.EXCERPT_LIMIT + _RECORD):
        cut = hit("fix", long)
        assert len(cut.content_excerpt) == excerpt.EXCERPT_LIMIT
        assert context_pack._stored_text(cut) is None
        listed = context_pack._session_changes([("memory:n/fix", cut, ("fix-record", *marked))])
        fixed = listed["session_changes"]["memory:n/fix"]["fixed"]
        shown = context_pack._line_text(cut)
        assert shown == cut.content_excerpt.removesuffix(" (#fix)")
        assert fixed == shown.replace("<", "&lt;").replace(">", "&gt;")
