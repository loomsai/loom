"""skill.check reports the operations a package names, and the report decides nothing.

A skill's text names operations and MCP tools in code spans. The report says, for the
serving build, which of those names it holds, the role each needs and how MCP serves
it. It runs no file and calls no model, and neither `ok` nor a refusal depends on it.
"""

from __future__ import annotations

import asyncio
from typing import Any

from pydantic import BaseModel

from server.identity.api.models_skills import SkillCheckInput
from server.identity.app import skills
from server.identity.domain import skill_format as sf
from server.operations.base import Operation, Role
from server.operations.registry import OPERATIONS_BY_NAME, index_by_name

FRONT = "---\nname: deploy-notes\ndescription: Use when deploying.\n---\n"


class _In(BaseModel):
    org: str


class _Out(BaseModel):
    ok: bool = True


async def _handler(_: Any) -> _Out:
    return _Out()


def _op(name: str, role: Role = Role.VIEWER) -> Operation:
    return Operation(
        name=name,
        input_model=_In,
        output_model=_Out,
        handler=_handler,
        idempotent=True,
        required_role=role,
        maturity="experimental",
    )


# A registry built here: a real op a toolset lists, a real op MCP hides, and two no
# roster names (reached through `loom_op`).
REGISTRY = index_by_name(
    [
        OPERATIONS_BY_NAME["memory.set"],
        OPERATIONS_BY_NAME["conflicts.allowlist_remove"],
        _op("notes.read"),
        _op("notes.write", Role.WRITER),
    ]
)
GROUPS = frozenset(name.split(".")[0] for name in REGISTRY)

BODY = """
Save with `memory.set`, or the tool `loom_memory_set`. An admin runs `conflicts.allowlist_remove`.

```bash
loom call notes.read            # reached by name
loom call notes.gone            # no build holds it
```

Not code: notes.write and loom_notes_write stay out of the report.
Tools: `loom_op`, `loom_activate`, `loom_notes_read`, `loom_conflicts_allowlist_remove`, `loom_nope`.
A path is not an op: `docs/notes.read`, `other.read`.
"""


def _report(files: list[tuple[str, str]]) -> dict[str, dict[str, Any]]:
    mentions = sf.package_mentions(files, GROUPS)
    entries = skills.operations_report(mentions, REGISTRY, code_upload_tools=False)
    assert len({(e.kind, e.name) for e in entries}) == len(entries)
    return {e.name: e.model_dump() for e in entries}


def test_known_and_unknown_names_are_each_reported_once_at_their_first_mention() -> None:
    report = _report([("SKILL.md", FRONT + BODY)])
    assert set(report) == {
        "memory.set",
        "loom_memory_set",
        "conflicts.allowlist_remove",
        "notes.read",
        "notes.gone",
        "loom_op",
        "loom_activate",
        "loom_notes_read",
        "loom_conflicts_allowlist_remove",
        "loom_nope",
    }
    assert report["memory.set"] == {
        "name": "memory.set",
        "kind": "op",
        "known": True,
        "required_role": "WRITER",
        "mcp": "tool",
        "toolsets": ["all", "atomic", "coding", "core"],
        "path": "SKILL.md",
        "line": 6,
    }
    # An op no build holds, and a tool no op derives: reported, with nothing else said.
    for name, kind, line in (("notes.gone", "op", 10), ("loom_nope", "tool", 14)):
        assert report[name] == {
            "name": name,
            "kind": kind,
            "known": False,
            "required_role": "",
            "mcp": "",
            "toolsets": [],
            "path": "SKILL.md",
            "line": line,
        }


def test_how_mcp_serves_a_known_name_is_one_of_three() -> None:
    report = _report([("SKILL.md", FRONT + BODY)])
    # An op MCP hides is `none`, whatever role it needs.
    hidden = report["conflicts.allowlist_remove"]
    assert (hidden["known"], hidden["mcp"], hidden["required_role"]) == (True, "none", "ADMIN")
    # An op on no roster is called by name through `loom_op`.
    by_name = report["notes.read"]
    assert (by_name["known"], by_name["mcp"], by_name["toolsets"]) == (True, "loom_op", [])
    assert by_name["required_role"] == "VIEWER"


def test_a_tool_name_carries_the_facts_of_the_op_it_derives_from() -> None:
    report = _report([("SKILL.md", FRONT + BODY)])
    tool, op = report["loom_memory_set"], report["memory.set"]
    assert tool["known"] and tool["kind"] == "tool"
    assert {k: tool[k] for k in ("required_role", "mcp", "toolsets")} == {
        k: op[k] for k in ("required_role", "mcp", "toolsets")
    }
    assert report["loom_notes_read"]["mcp"] == "loom_op"
    # The two tools no op owns are known and carry no role.
    for name in skills.UNOWNED_TOOLS:
        assert (report[name]["known"], report[name]["mcp"], report[name]["required_role"]) == (
            True,
            "tool",
            "",
        )
    # The tool name of a hidden op is not a tool the build lists.
    assert report["loom_conflicts_allowlist_remove"]["known"] is False


def test_an_upload_op_is_served_over_mcp_only_where_the_deployment_serves_it() -> None:
    registry = index_by_name([OPERATIONS_BY_NAME["code.scip_status"]])
    mentions = sf.operation_mentions("`code.scip_status` `loom_code_scip_status`", {"code"})
    off = skills.operations_report(mentions, registry, code_upload_tools=False)
    on = skills.operations_report(mentions, registry, code_upload_tools=True)
    assert [(e.known, e.mcp) for e in off] == [(True, "none"), (False, "")]
    assert [(e.known, e.mcp) for e in on] == [(True, "loom_op"), (True, "loom_op")]


def test_a_plane_search_is_a_tool_on_the_toolsets_that_list_it() -> None:
    """The other listings hide `memory.search` in favour of `loom_search`; the assistant
    toolset lists it, so `mcp` and `toolsets` say the same thing. `knowledge.search` is
    listed there and on `all`."""
    registry = index_by_name(
        [OPERATIONS_BY_NAME["memory.search"], OPERATIONS_BY_NAME["knowledge.search"]]
    )
    text = "`memory.search` `loom_memory_search` `knowledge.search` `loom_knowledge_search`"
    mentions = sf.operation_mentions(text, {"memory", "knowledge"})
    report = skills.operations_report(mentions, registry, code_upload_tools=False)
    assert sorted((e.name, e.known, e.mcp, e.toolsets) for e in report) == [
        ("knowledge.search", True, "tool", ["all", "assistant"]),
        ("loom_knowledge_search", True, "tool", ["all", "assistant"]),
        ("loom_memory_search", True, "tool", ["assistant"]),
        ("memory.search", True, "tool", ["assistant"]),
    ]


def test_the_first_mention_does_not_depend_on_the_order_of_the_files() -> None:
    files = [
        ("references/b.md", "`notes.read`\n"),
        ("SKILL.md", FRONT + "\n\n`notes.write`\n"),
        ("references/a.md", "x\n`notes.read` `notes.write`\n"),
        ("data.json", '{"example": "`notes.gone`"}'),
    ]
    for order in (files, list(reversed(files))):
        report = _report(order)
        # SKILL.md first, then by path; a file that is not Markdown has no code spans.
        assert {n: (e["path"], e["line"]) for n, e in report.items()} == {
            "notes.write": ("SKILL.md", 7),
            "notes.read": ("references/a.md", 2),
        }


def _check(files: list[dict[str, str]]) -> dict[str, Any]:
    out = asyncio.run(
        skills.handle_skill_check(SkillCheckInput(org="o", namespace="n", files=files))  # type: ignore[arg-type]
    )
    return out.model_dump()


def test_the_report_changes_neither_ok_nor_a_refusal() -> None:
    plain = _check([{"path": "SKILL.md", "text": FRONT + "\nSteps.\n"}])
    naming = _check([{"path": "SKILL.md", "text": FRONT + "\n`memory.gone` `loom_gone`\n"}])
    assert plain["ok"] and naming["ok"]
    assert naming["refusals"] == [] and naming["findings"] == plain["findings"] == []
    assert [(e["name"], e["known"]) for e in naming["operations"]] == [
        ("memory.gone", False),
        ("loom_gone", False),
    ]
    assert plain["operations"] == []
    # A refused package is still reported on, and the report adds no refusal.
    refused = _check(
        [
            {"path": "SKILL.md", "text": FRONT + "\n`memory.gone`\n"},
            {"path": "run.sh", "text": "x"},
        ]
    )
    assert [r["code"] for r in refused["refusals"]] == ["file_type"]
    assert [e["name"] for e in refused["operations"]] == ["memory.gone"]


def test_a_package_over_a_size_limit_is_answered_without_its_text_being_read() -> None:
    named = {"path": "SKILL.md", "text": FRONT + "\n`memory.gone`\n!`date`\n"}
    parts = [{"path": f"part{i}.md", "text": "x" * 90_000} for i in range(5)]
    answer = _check([named, *parts])
    assert [r["code"] for r in answer["refusals"]] == ["skill_too_large"]
    assert (answer["operations"], answer["content_sha256"]) == ([], "")
    assert (answer["name"], answer["file_count"]) == ("deploy-notes", 6)
    within = _check([named, *parts[:4]])
    assert [r["code"] for r in within["refusals"]] == ["shell_form"]
    assert [e["name"] for e in within["operations"]] == ["memory.gone"]


def test_the_handler_reads_the_serving_registry() -> None:
    answer = _check(
        [{"path": "SKILL.md", "text": FRONT + "\n`skill.check` `memory.set` `loom_search`\n"}]
    )
    by_name = {e["name"]: e for e in answer["operations"]}
    assert by_name["skill.check"]["known"] and by_name["skill.check"]["mcp"] == "loom_op"
    assert by_name["skill.check"]["required_role"] == "VIEWER"
    assert by_name["memory.set"]["mcp"] == "tool" and by_name["loom_search"]["known"]
    assert answer["name"] == "deploy-notes" and len(answer["content_sha256"]) == 64


def test_an_empty_package_answers_a_report() -> None:
    answer = _check([])
    assert answer["ok"] is False and [r["code"] for r in answer["refusals"]] == ["no_skill_md"]
    assert answer["operations"] == [] and answer["file_count"] == 0


def test_the_op_is_a_read_a_token_bounded_below_the_namespace_cannot_call() -> None:
    from server.identity.domain.read_scope import honours_read_scope

    op = OPERATIONS_BY_NAME["skill.check"]
    assert op.read_only and op.maturity == "experimental" and not op.audit
    assert not honours_read_scope("skill.check")


def test_the_ledger_keeps_the_name_and_hash_and_no_file() -> None:
    from server.observability.event_args import project_args, project_result

    body = {"org": "o", "namespace": "n", "files": [{"path": "SKILL.md", "text": FRONT}]}
    args = project_args(body)
    assert set(args) == {"_sha256"} and "deploy-notes" not in str(args)
    answer = _check(body["files"])  # type: ignore[arg-type]
    kept = project_result(answer, op_name="skill.check")
    assert kept == {"out_name": "deploy-notes", "out_content_sha256": answer["content_sha256"]}
    # A name the rules refuse is not answered, so the ledger keeps none of its text.
    front = "---\nname: Deploy notes password=hunter2xyz\ndescription: Use when deploying.\n---\n"
    refused = _check([{"path": "SKILL.md", "text": front}])
    assert {r["code"] for r in refused["refusals"]} == {"name_invalid", "secret"}
    assert refused["name"] == "" and refused["description"] == "Use when deploying."
    kept = project_result(refused, op_name="skill.check")
    assert kept == {"out_name": "", "out_content_sha256": refused["content_sha256"]}
