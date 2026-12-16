"""skill.check reports an argument an example call passes that its operation lacks.

A skill's text teaches calls by example. An example that passes an argument the
operation has no field for teaches a call whose argument the server ignores. The check
answers the finding `unknown_argument` for each, and refuses nothing.
"""

from __future__ import annotations

import ast
import asyncio
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from server.identity.api.models_skills import SkillCheckInput
from server.identity.app import skills
from server.identity.domain import skill_format as sf
from server.identity.domain.skill_arguments import ARGUMENT_FINDINGS_MAX, argument_findings
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME, index_by_name
from tests.unit.tracked_files import ROOT

FRONT = "---\nname: deploy-notes\ndescription: Use when deploying.\n---\n"
MOVED = ("known_fields", "_alias_names", "TRANSPORT_KEYS", "IDENTITY_KEYS")


class _In(BaseModel):
    org: str
    title: str = ""
    body: str = Field(default="", alias="text")


class _Out(BaseModel):
    ok: bool = True
    stored_at: str = ""


class _Open(BaseModel):
    model_config = ConfigDict(extra="allow")


async def _handler(_: Any) -> _Out:
    return _Out()


def _op(name: str, input_model: type[BaseModel] = _In, output_model: type[BaseModel] = _Out) -> Any:
    return Operation(
        name=name,
        input_model=input_model,
        output_model=output_model,
        handler=_handler,
        idempotent=True,
        required_role=Role.VIEWER,
        maturity="experimental",
    )


# The serving build's names, and a registry built here: an op no roster names (reached
# through `loom_op`), one whose input keeps extra fields, one whose answer does, and a
# real op MCP hides.
TAKEN = skills.taken_arguments(OPERATIONS_BY_NAME, code_upload_tools=False)
NOTES = skills.taken_arguments(
    index_by_name(
        [
            _op("notes.write"),
            _op("notes.open_input", input_model=_Open),
            _op("notes.open_answer", output_model=_Open),
            OPERATIONS_BY_NAME["conflicts.allowlist_remove"],
        ]
    ),
    code_upload_tools=False,
)


def _found(text: str, taken: Any = TAKEN, path: str = "SKILL.md") -> list[tuple[int, str, str]]:
    """Each finding of one Markdown file as its line, operation and argument."""
    notes = argument_findings([(path, text)], taken)
    assert all(n.code == "unknown_argument" and n.path == path for n in notes)
    return [(n.line, *n.message.split("`")[1::2]) for n in notes]  # type: ignore[misc]


def _check(files: list[dict[str, str]]) -> dict[str, Any]:
    out = asyncio.run(
        skills.handle_skill_check(SkillCheckInput(org="o", namespace="n", files=files))  # type: ignore[arg-type]
    )
    return out.model_dump()


def test_pinned_is_reported_for_memory_update() -> None:
    text = 'Pin it: `loom_op {op: "memory.update", arguments: {memory_key: "a", pinned: true}}`.\n'
    assert _found(text) == [(1, "memory.update", "pinned")]
    # The handler answers it as a finding of an accepted package.
    answer = _check([{"path": "SKILL.md", "text": FRONT + "\n" + text}])
    assert answer["ok"] and not answer["refusals"]
    assert answer["findings"] == [
        {
            "code": "unknown_argument",
            "path": "SKILL.md",
            "line": 6,
            "message": "SKILL.md line 6: `memory.update` takes no argument `pinned`",
        }
    ]


def test_dry_run_is_not_reported_for_memory_apply() -> None:
    assert not _found('`loom_op {op: "memory.apply", arguments: {dry_run: false}}`\n')
    assert _found('`loom_op {op: "memory.apply", arguments: {dry_runs: false}}`\n') == [
        (1, "memory.apply", "dry_runs")
    ]


def test_each_of_the_four_forms_is_read() -> None:
    text = "\n".join(
        [
            '`loom_op {op: "notes.write", arguments: {title: "a", one: 1}, query: "x"}`',
            '`{"op": "notes.write", "arguments": {"title": "a", "two": 2}}`',
            "`loom_notes_write {title: 'a', three: 3}`",
            "`notes.write {title: a, four: [1, 2], }`",
        ]
    )
    assert _found(text, NOTES) == [
        (1, "notes.write", "one"),
        (2, "notes.write", "two"),
        (3, "loom_notes_write", "three"),
        (4, "notes.write", "four"),
    ]
    # Nothing else is a call: another head, a call in parentheses, text after the brace.
    others = (
        "`loom call notes.write {nope: 1}`",
        "`notes.write({nope: 1})`",
        "`notes.write {nope: 1} then stop`",
        "`notes.write: {nope: 1}`",
        "`loom_op {op: notes.write}`",
        "`loom_op {op: notes.write, arguments: [nope]}`",
        "`loom_op {op: notes, arguments: {nope: 1}}`",
        "`loom_op {arguments: {nope: 1}}`",
    )
    assert not _found("\n".join(others), NOTES)


def test_a_bare_mapping_is_not_a_call() -> None:
    text = (
        "Call `notes.write` with `{nope: 1}`.\n"
        "`notes.write` `{nope: 1}`\n\n"
        "```\nnotes.write\n{nope: 1}\n```\n"
    )
    assert not _found(text, NOTES)


def test_a_call_fenced_over_several_lines_is_read() -> None:
    text = (
        "Save it:\n\n```\n"
        "notes.write {\n"
        '  title: "a",\n'
        "  nope: 1,\n"
        "  body: {\n    deep: 2\n  }\n"
        "}\n```\n"
    )
    assert _found(text, NOTES) == [(6, "notes.write", "nope")]
    enveloped = (
        '```json\n{\n  "op": "notes.write",\n  "arguments": {\n'
        '    "title": "a",\n    "nope": 1\n  }\n}\n```\n'
    )
    assert _found(enveloped, NOTES) == [(6, "notes.write", "nope")]


def test_a_fence_of_one_call_a_line_reports_each_once() -> None:
    one = "```\nnotes.write {nope: 1}\n```\n"
    assert _found(one, NOTES) == [(2, "notes.write", "nope")]
    several = "```\nnotes.write {nope: 1}\nnotes.write {title: a}\nnotes.write {nope: 1}\n```\n"
    assert _found(several, NOTES) == [(2, "notes.write", "nope"), (4, "notes.write", "nope")]


def test_identity_and_transport_keys_are_not_reported() -> None:
    assert not {"session_id", "agent", "explain"} & {*_In.model_fields, *_Out.model_fields}
    text = "`notes.write {session_id: s, agent: a, explain: true, consumer: c, run_id: r}`\n"
    assert not _found(text, NOTES)


def test_an_output_field_is_not_reported() -> None:
    assert _found("`notes.write {stored_at: x, stored: y}`\n", NOTES) == [
        (1, "notes.write", "stored")
    ]


def test_an_alias_is_not_reported() -> None:
    assert not _found("`notes.write {text: x, body: y}`\n", NOTES)


def test_placeholders_are_skipped() -> None:
    spans = (
        '`loom_op {op: "tracker.similar", arguments: {…}}`',
        "`memory.move {…, value: <paragraph>}`",
        '`loom_op {op: "connection.list", arguments: {org}}`',
        "`memory.update {..., <fields>, memory_key}`",
    )
    for span in spans:
        assert not _found(span + "\n"), span
    # A key that is not shaped as a field name is not compared.
    assert not _found('`notes.write {Title: 1, "two words": 2, 9lives: 3, <<: *base}`\n', NOTES)


def test_a_model_that_keeps_extra_fields_is_skipped() -> None:
    assert NOTES["notes.open_input"] is None and NOTES["notes.open_answer"] is None
    for name in ("notes.open_input", "notes.open_answer", "loom_notes_open_input"):
        assert not _found(f"`{name} {{nope: 1}}`\n", NOTES), name


def test_an_unknown_operation_reports_no_argument() -> None:
    text = '`notes.gone {nope: 1}` `loom_op {op: "notes.gone", arguments: {nope: 1}}`\n'
    assert not _found(text, NOTES)
    assert not _found("`memory.gone {nope: 1}` `loom_gone {nope: 1}`\n")


def test_a_tool_mcp_does_not_serve_reports_no_argument() -> None:
    assert _found("`conflicts.allowlist_remove {nope: 1}`\n", NOTES) == [
        (1, "conflicts.allowlist_remove", "nope")
    ]
    assert not _found("`loom_conflicts_allowlist_remove {nope: 1}`\n", NOTES)
    # The two tools no operation owns are not names a mapping is checked against.
    assert not {"loom_op", "loom_activate"} & TAKEN.keys()
    assert not _found("`loom_activate {nope: 1}` `loom_op {nope: 1}`\n")


def test_a_refused_package_reports_no_argument() -> None:
    call = '\n`loom_op {op: "memory.update", arguments: {pinned: true}}`\n'
    accepted = _check([{"path": "SKILL.md", "text": FRONT + call}])
    assert [f["code"] for f in accepted["findings"]] == ["unknown_argument"]
    refused = _check(
        [{"path": "SKILL.md", "text": FRONT + call}, {"path": "run.sh", "text": "echo\n"}]
    )
    assert not refused["ok"] and refused["refusals"]
    assert "unknown_argument" not in [f["code"] for f in refused["findings"]]


def test_a_package_with_no_markdown_or_over_a_limit_reports_no_argument() -> None:
    call = "`notes.write {nope: 1}`\n"
    assert not argument_findings([("notes.txt", call)], NOTES)
    assert not argument_findings([("big.md", call + "x" * sf.FILE_BYTES_MAX)], NOTES)
    many = [(f"f{i}.md", call) for i in range(sf.FILES_MAX + 1)]
    assert not argument_findings(many, NOTES)
    assert len(argument_findings(many[:-1], NOTES)) == ARGUMENT_FINDINGS_MAX


def test_at_most_twenty_findings_a_package() -> None:
    lines = "".join(f"`notes.write {{nope_{i}: 1}}`\n" for i in range(15))
    files = [("b.md", lines), ("SKILL.md", lines), ("a.md", lines)]
    notes = argument_findings(files, NOTES)
    assert ARGUMENT_FINDINGS_MAX == 20 and len(notes) == 20
    # The first in file order, `SKILL.md` first, and then line order.
    assert [(n.path, n.line) for n in notes] == [
        *(("SKILL.md", line) for line in range(1, 16)),
        *(("a.md", line) for line in range(1, 6)),
    ]


def test_the_message_opens_with_the_file_and_the_line() -> None:
    (note,) = argument_findings([("references/calls.md", "\n\n`notes.write {nope: 1}`\n")], NOTES)
    assert (note.code, note.path, note.line) == ("unknown_argument", "references/calls.md", 3)
    assert note.message == "references/calls.md line 3: `notes.write` takes no argument `nope`"


def test_code_blocks_answers_each_fenced_block_whole() -> None:
    text = "a `b`\n```json\n{\n  x\n}\n```\n\n~~~\none\n~~~\n```\n```\n````\nopen\n"
    assert list(sf.code_blocks(text)) == [(3, "{\n  x\n}"), (9, "one"), (14, "open")]
    # The fence rule is the one `code_spans` has: the lines it answers of a fence are
    # the fence lines and the blocks' lines.
    fenced = [n for n, _ in sf.code_spans(text) if n > 1]
    assert fenced == [2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14]


def test_the_transport_and_the_check_share_one_definition() -> None:
    tree = ast.parse((ROOT / "server/transport/arg_check.py").read_text())
    assigned = {
        target.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign | ast.AnnAssign)
        for target in (node.targets if isinstance(node, ast.Assign) else [node.target])
        if isinstance(target, ast.Name)
    }
    defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert not (assigned | defined) & set(MOVED)

    offenders = []
    for folder in ("server", "tests"):
        for path in sorted((ROOT / folder).rglob("*.py")):
            source = path.read_text()
            if "arg_check" not in source:  # only a file that names the module is parsed
                continue
            for node in ast.walk(ast.parse(source)):
                if (
                    isinstance(node, ast.ImportFrom)
                    and node.module == "server.transport.arg_check"
                    and {a.name for a in node.names} & set(MOVED)
                ):
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert offenders == []

    from server.operations import arguments
    from server.transport import arg_check

    assert arg_check.known_fields is arguments.known_fields
    assert arguments.IDENTITY_KEYS <= TAKEN["memory.update"]  # type: ignore[operator]
    assert arguments.TRANSPORT_KEYS <= TAKEN["memory.update"]  # type: ignore[operator]


def test_a_package_at_the_size_limit_is_checked_in_linear_time() -> None:
    # About 400,000 bytes of mappings in 5,000 spans: four files at the file limit, half
    # the spans inline and half the lines of one fence. Only the last file read passes
    # an argument its operation lacks, so every file is read to its end.
    taken = "notes.write {title: 'a', body: [1, 2, {deep: (3)}], text: \"x, y: z\"}"
    taken, lacking = taken.ljust(75), taken.replace("text:", "nope:").ljust(75)
    assert len(taken) == len(lacking) == 75
    inline = "".join(f"- `{taken}`\n" for _ in range(1_250))
    files = [
        ("SKILL.md", inline),
        ("a.md", "```\n" + f"{taken}   \n" * 1_250),
        ("b.md", inline),
        ("c.md", "```\n" + f"{lacking}   \n" * 1_250),
    ]
    assert sum(len(text) for _, text in files) > 397_000
    assert all(len(text) <= sf.FILE_BYTES_MAX for _, text in files)
    start = time.perf_counter()
    notes = argument_findings(files, NOTES)
    assert time.perf_counter() - start < 1.0
    assert [(n.path, n.line) for n in notes] == [("c.md", line) for line in range(2, 22)]


def test_hostile_spans_are_skipped() -> None:
    deep = "notes.write " + "{a: " * 50 + "1" + "}" * 50
    hostile = [
        "notes.write {nope: 1",
        "notes.write {nope: 1}}",
        "notes.write {nope: [1}",
        "notes.write {nope: it's}",
        'notes.write {nope: "unclosed}',
        'notes.write {"nope: 1}',
        "notes.write {nope: 1)",
        "notes.write {base: &base {nope: 1}, <<: *base}}",
        "notes.write {title: &t a, <<: *t, *t: 1, ? [a, b] : 2}",
        "loom_op {op: &name notes.write, arguments: *name}",
        "loom_op {op: notes.write, arguments: {nope: 1}",
        "loom_op {op: notes.write, arguments: {nope: 1}}}",
        "notes.write " + '"\\' * 30_000 + "}",
        "notes.write " + "{" * 100_000 + "}",
        "notes.write {" + "nope: '" * 12_001 + "}",
    ]
    assert max(len(line) for line in hostile) >= 100_000
    for line in hostile:
        for text in (f"`{line}`\n", f"```\n{line}\n```\n"):
            assert not _found(text, NOTES), line[:60]
    # Nesting is read to any depth, and only the top level is compared.
    assert _found(f"`{deep}`\n", NOTES) == [(1, "notes.write", "a")]
    start = time.perf_counter()
    answer = _check(
        [{"path": "SKILL.md", "text": FRONT + "\n```\n" + "\n".join(hostile[:12]) + "\n```\n"}]
    )
    assert time.perf_counter() - start < 1.0
    assert answer["ok"] and not answer["refusals"] and not answer["findings"]
