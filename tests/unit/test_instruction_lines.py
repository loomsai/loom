"""The marker an instruction-file line carries for a memory, the files that count, and the
line edits a plan makes to such a file."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from server.memory.domain.instruction_lines import (
    HEADING,
    LEARNED,
    NIL_ID,
    Edits,
    LineEdit,
    apply,
    default_target,
    file_markers,
    id12,
    loaded_path,
    marker_for,
    parse,
    parse_marker,
    restates,
    rule_lines,
    rule_text,
    startup_paths,
    unified_diff,
    uuid_prefix,
)

ROOT = Path(__file__).resolve().parents[2]
M1 = "loom:0123456789ab.01234567"
M2 = "loom:abcdefabcdef.89abcdef"

_ID = "3F2A9C1E-7B4D-4E5F-8A9B-0C1D2E3F4A5B"
_SHA = "9e1c22ab" + "0" * 56


def test_marker_for_and_parse_roundtrip() -> None:
    marker = marker_for(_ID, _SHA)
    assert marker == "loom:3f2a9c1e7b4d.9e1c22ab"
    assert parse_marker(marker) == ("3f2a9c1e7b4d", "9e1c22ab")
    assert parse_marker(marker)[0] == id12(_ID)


def test_uuid_prefix_form() -> None:
    # The text form of the memory id starts with the prefix, so a locate can match it.
    prefix = uuid_prefix(id12(_ID))
    assert prefix == "3f2a9c1e-7b4d"
    assert _ID.lower().startswith(prefix)
    assert id12(NIL_ID) == "000000000000"


@pytest.mark.parametrize(
    ("path", "loaded"),
    [
        ("AGENTS.md", True),
        ("CLAUDE.md", True),
        ("AGENTS.override.md", True),
        ("CLAUDE.local.md", True),
        ("sub/dir/AGENTS.md", True),
        (".claude/CLAUDE.md", True),
        (".claude/rules/sql.md", True),
        (".claude/rules/area/deep.md", True),
        ("GEMINI.md", False),
        ("README.md", False),
        ("agents.md", False),
        ("docs/AGENTS.md.bak", False),
        (".claude/skills/x/SKILL.md", False),
        (".claude/rules/notes.txt", False),
        ("", False),
    ],
)
def test_loaded_path(path: str, loaded: bool) -> None:
    assert loaded_path(path) is loaded


# ---- parsing


def test_parse_bom_eol_final_newline() -> None:
    doc = parse("\ufeff# App\r\n\r\nRun make check.")
    assert (doc.bom, doc.eol, doc.final_eol) == (True, "\r\n", False)
    assert list(doc.lines) == ["# App", "", "Run make check."]
    assert not parse("").lines


def test_setup_and_fence_untouched() -> None:
    text = (
        "# App\n"
        "<!-- loom:start v1 -->\n"
        f"- setup rule <!-- {M1} -->\n"
        "<!-- loom:end -->\n"
        "```md\n"
        f"- fenced rule <!-- {M2} -->\n"
        "```\n"
        "Tail line.\n"
    )
    doc = parse(text)
    assert file_markers(doc) == []
    assert [i for i, _ in rule_lines(doc)] == [0 + 7]
    new, _ = apply(doc, Edits(add=[f"- added <!-- {M1} -->"]))
    assert new.startswith(text)


def test_unterminated_setup_blocks_to_end() -> None:
    doc = parse(f"# App\n<!-- loom:start\n- a <!-- {M1} -->\n")
    assert (sorted(doc.blocked), doc.trailing_setup, file_markers(doc)) == ([1, 2], 1, [])


def test_comment_block_blocked() -> None:
    """A comment block runs from a line that starts `<!--` without closing it through the
    line that holds `-->`, the marker's own included; a one-line comment and an inline
    `<!--` open none. An unterminated block runs to the end."""
    text = (
        "# App\n"
        "<!--\n"
        "- old rule\n"
        f"- commented rule <!-- {M1} -->\n"
        "<!-- one line -->\n"
        "Never write `<!--` alone.\n"
        "- live rule\n"
        "  <!-- opened\n"
        "- tail\n"
    )
    doc = parse(text)
    assert sorted(doc.blocked) == [1, 2, 3, 7, 8]
    assert file_markers(doc) == []
    assert [i for i, _ in rule_lines(doc)] == [5, 6]


# A copy of AGENTS.md that `loom instructions sync` wrote, with AGENTS.md's own learned section.
_COPY = (
    "<!-- loom-sync: generated from AGENTS.md (sha256:0123456789ab); edit AGENTS.md, then run "
    f"loom instructions sync -->\n\n# Rules\n\n{LEARNED}\n{HEADING}\n\n- copied <!-- {M2} -->\n\n"
    "<!-- loom-sync: end -->\n"
)


def test_generated_block_is_read_and_ends_the_learned_section() -> None:
    """The client reads a generated block, so its markers and rule lines count, but the
    learned section ends at its header: a rule added there lands above it, never inside."""
    doc = parse(f"# App\n\n{LEARNED}\n{HEADING}\n\n- a <!-- {M1} -->\n\n{_COPY}")
    assert (doc.section, doc.generated, doc.blocked) == ((2, 7), set(range(7, 17)), set())
    assert [i for i, _, _ in file_markers(doc)] == [5, 14]
    assert [i for i, _ in rule_lines(doc)] == [5, 14]
    new, edits = apply(doc, Edits(add=[_ADD]))
    assert edits == [LineEdit("insert", 7, (_ADD,))]
    assert new.endswith(f"- a <!-- {M1} -->\n{_ADD}\n\n{_COPY}")


def test_section_before_trailing_generated_block() -> None:
    """A learned section inside the copy is AGENTS.md's: a new one goes above the block."""
    doc = parse(f"# App\n\n{_COPY}")
    assert (doc.section, doc.generated_start) == (None, 2)
    new, _ = apply(doc, Edits(add=[_ADD]))
    assert new == f"# App\n\n{LEARNED}\n{HEADING}\n\n{_ADD}\n\n{_COPY}"


def test_section_before_a_generated_block_with_text_below() -> None:
    """Text of the file's own below the copy keeps a new section above the copy, where
    `loom instructions sync` wants every lesson line."""
    doc = parse(f"# App\n\n{_COPY}\n## Local notes\n")
    new, _ = apply(doc, Edits(add=[_ADD]))
    assert new == f"# App\n\n{LEARNED}\n{HEADING}\n\n{_ADD}\n\n{_COPY}\n## Local notes\n"


def test_a_generated_block_keeps_its_fences_and_comments_blocked() -> None:
    """A fenced example in the copy is code, as in its source: no rule, no cited line and no
    import. A fence the copy leaves open ends at its end marker."""
    header, end = _COPY.splitlines()[0], "<!-- loom-sync: end -->"
    copy = (
        f"{header}\n\n# Rules\n\n```md\n@AGENTS.md\n- fenced <!-- {M1} -->\n```\n"
        f"<!--\n- commented\n-->\n- copied\n\n```text\nopen\n\n{end}\n"
    )
    text = f"# App\n\n{copy}\n- after\n"
    doc = parse(text)
    assert doc.generated == set(range(2, 19))
    assert sorted(doc.blocked) == [6, 7, 8, 9, 10, 11, 12, 15, 16, 17]
    assert [i for i, _ in rule_lines(doc)] == [13, 20]
    assert file_markers(doc) == []
    texts = {"CLAUDE.md": text, "AGENTS.md": "x"}
    assert default_target(texts, "claude-code") == "CLAUDE.md"
    assert startup_paths(texts, "claude-code", "CLAUDE.md") == {"CLAUDE.md"}


_SETUP = f"<!-- loom:start -->\n- Use the index. <!-- {M2} -->\n<!-- loom:end -->\n"


@pytest.mark.parametrize(
    ("block", "lines", "copy"),
    [(_COPY, 10, True), (_SETUP, 3, False)],
    ids=["generated", "setup"],
)
def test_a_comment_left_open_above_a_block_ends_at_its_marker(
    block: str, lines: int, copy: bool
) -> None:
    """The `-->` of a block's marker line ends a comment block left open above it, so the
    client reads the block and the command that wrote it finds it there. The block starts
    at the comment's first line: no line of it is edited, and a new section that would go
    above the block goes above the comment, where the client reads it and the next plan
    finds it."""
    head = "# Mine\n\n<!-- draft notes\n"
    doc = parse(head + block)
    span = set(range(2, 3 + lines))
    assert (doc.generated, doc.blocked) == ((span, {2}) if copy else (set(), span))
    assert (doc.section, doc.generated_start, doc.trailing_setup) == (
        (None, 2, None) if copy else (None, None, 2)
    )
    new, edits = apply(doc, Edits(add=[_ADD]))
    assert edits == [LineEdit("insert", 3, (LEARNED, HEADING, "", _ADD, ""))]
    assert new == f"# Mine\n\n{LEARNED}\n{HEADING}\n\n{_ADD}\n\n<!-- draft notes\n{block}"
    assert parse(new).section == (2, 7)


def test_learned_section_bounds() -> None:
    doc = parse(f"# App\n\n{LEARNED}\n{HEADING}\n\n- a <!-- {M1} -->\n\n## Next\nprose\n")
    assert doc.section == (2, 7)
    assert file_markers(doc) == [(5, "0123456789ab", "01234567")]


@pytest.mark.parametrize(
    ("value", "refusal"),
    [
        (1, "not_text"),
        ("  ", "not_text"),
        ("one\ntwo", "multi_line"),
        ("a <!-- b -->", "has_html_comment"),
        ("x" * 401, "too_long"),
        ("- Run   make check.\n", ""),
    ],
)
def test_rule_text_refusals(value: object, refusal: str) -> None:
    text, got = rule_text(value)
    assert got == refusal
    assert text == ("Run make check." if not refusal else "")


# ---- restatement


def test_restates_exact_canonical() -> None:
    assert restates("Run make check.", "run MAKE check")
    assert not restates("use npm", "use pnpm")


def test_benign_allowlist() -> None:
    assert restates("Run make check before a push.", "Always run make check before a push here.")
    assert not restates("Run make check before a push.", "Run make check before a push, rather.")


def test_forbidden_prefix_not_stated() -> None:
    assert not restates("push to main", "Forbidden: push to main")


def test_contained_negation_is_not_stated() -> None:
    assert not restates("use the cache", "do not use the cache")


def test_containment_length_cap() -> None:
    assert not restates("run tests", "please always run tests here in this repository project")


def test_line_shorter_than_memory_not_stated() -> None:
    assert not restates("Run make check before a push.", "Run make check.")


def test_restatement_gate_fixture() -> None:
    """Every exact pair is already stated; no paraphrase, contradiction or unrelated pair
    is (0 false "already stated"). The line goes through `rule_lines`, as in a plan."""
    path = ROOT / "tests/unit/fixtures/instruction_restatement_pairs.json"
    rows = json.loads(path.read_text())
    kinds = [r["kind"] for r in rows]
    assert {k: kinds.count(k) for k in set(kinds)} == {
        "exact": 50,
        "paraphrase": 50,
        "contradiction": 50,
        "unrelated": 50,
    }
    wrong = [
        r
        for r in rows
        if restates(rule_text(r["memory"])[0], rule_lines(parse(r["line"]))[0][1])
        != (r["kind"] == "exact")
    ]
    assert wrong == []


# ---- edits

_ADD = f"- added <!-- {M1} -->"
EDIT_CASES: dict[str, tuple[str, Edits]] = {
    "add": (f"# App\n\n{LEARNED}\n{HEADING}\n\n- old <!-- {M2} -->\n", Edits(add=[_ADD])),
    "replace": (f"# App\n- old <!-- {M2} -->\n", Edits(replace={1: f"- new <!-- {M2} -->"})),
    "remove": (f"# App\n- old <!-- {M2} -->\nTail.\n", Edits(remove={1})),
    "mark": ("# App\n- Run make check.  \n", Edits(mark={1: M1})),
    "new file": ("", Edits(add=[_ADD])),
    "no final newline": ("# App\n- Run make check.", Edits(mark={1: M1}, add=[_ADD])),
    "crlf": (
        f"\ufeff# App\r\n- old <!-- {M2} -->\r\n- keep\r\n",
        Edits(remove={1}, mark={2: M1}, add=[_ADD]),
    ),
    "trailing setup": ("# App\n<!-- loom:start -->\nx\n<!-- loom:end -->\n", Edits(add=[_ADD])),
}


def _client_apply(old: str, edits: list[LineEdit], eol: str) -> str:
    """The edits applied as `InstructionEdit` tells a client to: in the order given, a
    replaced or marked line keeping its line end, an inserted one taking `eol`, the last
    line ending as the old text's last line did, an empty text gaining one."""
    rows = [
        [line.rstrip("\r\n"), line[len(line.rstrip("\r\n")) :]] for line in old.splitlines(True)
    ]
    for e in edits:
        i = e.line - 1
        if e.op == "insert":
            rows[i:i] = [[line, ""] for line in e.lines]
        elif e.op == "remove":
            del rows[i]
        elif e.op == "replace":
            rows[i][0] = e.lines[0]
        else:
            rows[i][0] = f"{rows[i][0].rstrip()} <!-- {e.marker} -->"
    text = "".join(line + (end or eol) for line, end in rows)
    return text if old.endswith("\n") or not old else text.rstrip("\r\n")


@pytest.mark.parametrize("case", sorted(EDIT_CASES))
def test_edits_match_new_text(case: str) -> None:
    old, edits = EDIT_CASES[case]
    doc = parse(old)
    new, line_edits = apply(doc, edits)
    assert [e.line for e in line_edits] == sorted((e.line for e in line_edits), reverse=True)
    got = _client_apply(old.removeprefix("\ufeff"), line_edits, doc.eol)
    assert ("\ufeff" if doc.bom else "") + got == new


def test_apply_adds_to_existing_section() -> None:
    new, _ = apply(parse(EDIT_CASES["add"][0]), Edits(add=[_ADD]))
    assert new.endswith(f"- old <!-- {M2} -->\n{_ADD}\n")


def test_section_before_trailing_setup() -> None:
    new, _ = apply(parse(EDIT_CASES["trailing setup"][0]), Edits(add=[_ADD]))
    assert new == (
        f"# App\n\n{LEARNED}\n{HEADING}\n\n{_ADD}\n\n<!-- loom:start -->\nx\n<!-- loom:end -->\n"
    )


def test_new_file_is_section_only() -> None:
    new, _ = apply(parse(""), Edits(add=[_ADD]))
    assert new == f"{LEARNED}\n{HEADING}\n\n{_ADD}\n"


def test_mark_appends_marker() -> None:
    new, edits = apply(parse(EDIT_CASES["mark"][0]), Edits(mark={1: M1}))
    assert new == f"# App\n- Run make check. <!-- {M1} -->\n"
    assert edits == [LineEdit("mark", 2, marker=M1)]


def test_crlf_bom_roundtrip() -> None:
    old, edits = EDIT_CASES["crlf"]
    new, _ = apply(parse(old), edits)
    assert new.startswith("\ufeff# App\r\n")
    assert "\n" not in new.replace("\r\n", "")
    assert parse(new).section is not None


@pytest.mark.parametrize("case", sorted(EDIT_CASES))
def test_git_apply_accepts_diff(case: str, tmp_path: Path) -> None:
    old, edits = EDIT_CASES[case]
    new, _ = apply(parse(old), edits)
    diff = unified_diff("AGENTS.md", old, new, new_file=not old)
    if old:
        (tmp_path / "AGENTS.md").write_bytes(old.encode())
    (tmp_path / "change.diff").write_bytes(diff.encode())
    subprocess.run(["git", "init", "-q"], cwd=tmp_path, check=True)
    subprocess.run(["git", "apply", "change.diff"], cwd=tmp_path, check=True)
    assert (tmp_path / "AGENTS.md").read_bytes() == new.encode()


def test_unchanged_text_has_no_diff() -> None:
    assert unified_diff("AGENTS.md", "a\n", "a\n") == ""


# ---- which file a client reads


def test_default_target() -> None:
    assert default_target({"CLAUDE.md": "@AGENTS.md\n", "AGENTS.md": "x"}, "claude-code") == (
        "AGENTS.md"
    )
    assert default_target({"CLAUDE.md": "Rules.\n", "AGENTS.md": "x"}, "claude-code") == "CLAUDE.md"
    assert default_target({"AGENTS.md": "x"}, "claude-code") == "AGENTS.md"
    assert default_target({"AGENTS.md": "x", "AGENTS.override.md": "y"}, "codex") == (
        "AGENTS.override.md"
    )


def test_default_target_claude_dir() -> None:
    texts = {".claude/CLAUDE.md": "@../AGENTS.md\n", "AGENTS.md": "x"}
    assert default_target(texts, "claude-code") == "AGENTS.md"


def test_default_target_bare_repository() -> None:
    assert default_target({}, "claude-code") == default_target({}, "codex") == "AGENTS.md"


def test_default_target_empty_claude_md() -> None:
    assert default_target({"CLAUDE.md": "<!-- only a comment -->\n"}, "") == "CLAUDE.md"


def test_startup_paths() -> None:
    claude = {"CLAUDE.md": "Rules.\n", "AGENTS.md": "x", "GEMINI.md": "y"}
    assert startup_paths(claude, "claude-code", "CLAUDE.md") == {"CLAUDE.md"}
    imports = {"CLAUDE.md": "@AGENTS.md\n", "AGENTS.md": "x"}
    assert startup_paths(imports, "claude-code", "AGENTS.md") == {"CLAUDE.md", "AGENTS.md"}
    empty = {"CLAUDE.md": "", "AGENTS.md": "x"}
    assert startup_paths(empty, "claude-code", "CLAUDE.md") == {"CLAUDE.md", "AGENTS.md"}
    assert startup_paths(claude, "codex", "AGENTS.md") == {"AGENTS.md"}
    fenced = {"CLAUDE.md": "```\n@AGENTS.md\n```\nRules.\n", "AGENTS.md": "x"}
    assert startup_paths(fenced, "claude-code", "CLAUDE.md") == {"CLAUDE.md"}
    commented = {"CLAUDE.md": "Rules.\n<!--\n@AGENTS.md\n-->\n", "AGENTS.md": "x"}
    assert startup_paths(commented, "claude-code", "CLAUDE.md") == {"CLAUDE.md"}
    assert default_target(commented, "claude-code") == "CLAUDE.md"


def test_default_target_matches_plugin_fixture() -> None:
    """The table the plugin's `targetFile` test runs too, so both pick one file."""
    path = ROOT / "integrations/claude-code-plugin/tests/fixtures/instruction-targets.json"
    cases = json.loads(path.read_text())["cases"]
    assert len(cases) == 9
    for case in cases:
        assert default_target(case["files"], case["client"]) == case["target"], case["name"]
