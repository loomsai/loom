"""memory.for_file's ledger row: what its documents part printed, the sections it named
and the document tokens the calling plugin printed in the session so far (D-91)."""

from __future__ import annotations

import json

from server.core import request_work as rw
from server.observability.event_args import project_args, project_result, request_work_columns


def test_documents_counts_reach_the_ledger() -> None:
    """Fails when the row does not count the covering rows, tokens and marks the answer's
    documents part printed, names more than three sections, cuts a section's key, or drops
    the plugin's session total."""
    answer = {
        "path": "src/a.py",
        "total": 0,
        "documents": [{"line": "a"}, {"line": "b"}],
        "documents_tokens_estimate": 41,
        "document_marks": [{"line": "m"}],
    }
    out = project_result(answer, op_name="memory.for_file")
    assert (out["out_documents_shown"], out["out_document_tokens"], out["out_document_marks"]) == (
        "2",
        "41",
        "1",
    )
    assert "out_documents_shown" not in project_result({"path": "a"}, op_name="memory.for_file")
    assert "out_documents_shown" not in project_result(answer, op_name="memory.get")
    bag = rw.begin()
    long_uri = "doc://" + "x," * 200
    for i in range(4):
        rw.note_document_section("docs", f"{long_uri}{i}", f"s{i}")
    sections = json.loads(request_work_columns(bag)["out_document_sections"])
    assert len(sections) == 3
    assert sections[0] == f"docs|{long_uri[:160]}#s0" and all("#s" in s for s in sections)
    args = project_args({"path": "src/a.py", "session_document_tokens": 1200})
    assert args["session_document_tokens"] == "1200"
