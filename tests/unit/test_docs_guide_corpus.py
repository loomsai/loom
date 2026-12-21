"""`docs/guides/bring-a-document-corpus.md` against the code: every operation the guide
names is registered, and every `loom` command it prints is a command with those flags
and, for `loom call`, those fields. The check reads a page and returns its faults, so
the last case can hand it a wrong line."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit._docs_tables import ops_in
from tests.unit.test_without_dashboard_guide import (
    command_faults,
    field_faults,
    flag_faults,
    operation_faults,
)

ROOT = Path(__file__).resolve().parents[2]
GUIDE = ROOT / "docs/guides/bring-a-document-corpus.md"
# The operations the guide is about: a page that stops naming one no longer says which
# piece serves that task.
NAMED = {
    "knowledge.bulk_add",
    "knowledge.source.worker_assign",
    "code.repo.set_documents",
    "knowledge.search",
    "knowledge.list",
    "insights.query",
    "knowledge.source.exclude",
    "knowledge.source.sync_now",
}
# A fenced block at any indent: a list item's block is indented.
_FENCE = re.compile(r"^[ \t]*```.*?^[ \t]*```", re.MULTILINE | re.DOTALL)
# An operation named as a JSON value: the `op` of a `loom_op` call.
_OP_VALUE = re.compile(r'"op":\s*"([^"]+)"')


def named_operations(page: Path) -> list[str]:
    """The operations a page names: its code spans of an operation's form outside code
    blocks, and the `op` of each JSON body."""
    text = page.read_text(encoding="utf-8")
    return ops_in(_FENCE.sub("", text)) + _OP_VALUE.findall(text)


def faults(page: Path) -> list[str]:
    """The operations of the page the registry lacks, then what its printed commands
    name that the CLI lacks: a command, a flag, a `loom call` target or one of its
    fields."""
    unknown = [
        f"{op}: not an operation" for op in named_operations(page) if op not in OPERATIONS_BY_NAME
    ]
    return [
        *unknown,
        *operation_faults(page),
        *command_faults(page),
        *flag_faults(page),
        *field_faults(page),
    ]


def test_every_op_and_command_the_guide_names_exists() -> None:
    # A page read for nothing would pass: the guide names these operations.
    assert set(named_operations(GUIDE)) >= NAMED
    assert not faults(GUIDE)


@pytest.mark.parametrize(
    "page",
    [
        "`knowledge.bulk_ad` loads the batch.",
        "`knowlege.search` finds it.",
        '```json\n{"op": "knowledge.serch", "arguments": {}}\n```\n',
        "- A list item:\n\n  ```bash\n  loom call knowledge.serch query=x\n  ```\n",
        "`loom knowledge source asign --name notes`",
        "`loom knowledge source exclude --nam notes`",
        "`loom call knowledge.search topk=5`",
    ],
)
def test_the_check_refuses_a_wrong_name(page: str, tmp_path: Path) -> None:
    made_up = tmp_path / "page.md"
    made_up.write_text(page, encoding="utf-8")
    assert len(faults(made_up)) == 1
