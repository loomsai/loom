"""`loom knowledge source worker-capabilities`: the body it sends, the line it prints a
key, and its exit code."""

from __future__ import annotations

import json

import pytest

from tests.unit.test_cli_knowledge_source_worker import (
    COMMON,
    CONNECTION,
    DIGEST,
    PROFILE,
    WORKER,
    Server,
    _run,
)
from tests.unit.test_cli_knowledge_source_worker import posted as posted  # the fixture

OP = "knowledge.source.worker_capabilities"
ARGV = ["worker-capabilities", *COMMON, *PROFILE, "--connection-id", CONNECTION]
ACCOUNT = {
    "org": "acme",
    "namespace": "docs",
    "worker_id": WORKER,
    "profile_digest": DIGEST,
    "connection_id": CONNECTION,
}
# The server answers its keys in this order; the command prints its own.
WORDS = {
    "document_permissions": "unsupported",
    "complete_enumeration": "unknown",
    "list_changes": "unsupported",
    "subscriptions": "supported",
    "removal_evidence": "unsupported",
    "revisions": "unsupported",
    "search": "unsupported",
    "listing": "supported",
}


def test_one_key_a_line_in_the_fixed_order(
    posted: Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a key is missing, when the lines follow the answer's order and not the
    documented one, or when an answered call says anything on standard error."""
    posted.answer = {"status": "ok"} | WORDS
    assert _run(ARGV) == 0
    assert posted == [{"op": OP, "body": ACCOUNT, "timeout": None}]
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "listing: supported",
        "search: unsupported",
        "revisions: unsupported",
        "removal_evidence: unsupported",
        "subscriptions: supported",
        "list_changes: unsupported",
        "complete_enumeration: unknown",
        "document_permissions: unsupported",
    ]
    assert err == ""


def test_a_word_cannot_break_its_line(posted: Server, capsys: pytest.CaptureFixture[str]) -> None:
    """Fails when a word from a server that answers outside the closed set starts a
    second line or an escape sequence."""
    posted.answer = {"status": "ok"} | WORDS | {"search": "supported\nlisting: \x1b[2Jno"}
    assert _run(ARGV) == 0
    out = capsys.readouterr().out
    assert out.splitlines()[1] == "search: supported listing:  [2Jno" and out.count("\n") == 8


def test_json_prints_the_answer(posted: Server, capsys: pytest.CaptureFixture[str]) -> None:
    posted.answer = {"status": "ok"} | WORDS
    assert _run([*ARGV, "--json"]) == 0
    out, err = capsys.readouterr()
    assert json.loads(out) == posted.answer and err == ""


@pytest.mark.parametrize(
    "status", ["denied", "reconnect", "unsupported", "overloaded", "timeout", "unavailable"]
)
def test_a_status_that_is_not_ok_exits_1(
    posted: Server, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    """Fails when a refusal exits 0 or prints a key, as if the server had answered."""
    posted.answer = {"status": status} | dict.fromkeys(WORDS)
    assert _run(ARGV) == 1
    out, err = capsys.readouterr()
    assert out == "" and err.splitlines() == [f"{OP} → {status}"]
