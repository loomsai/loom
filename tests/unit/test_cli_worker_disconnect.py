"""`loom knowledge source worker-disconnect`: the body it sends, the sentence it prints
for each `credential` word, and its exit code."""

from __future__ import annotations

from typing import Any

import pytest

from tests.unit.test_cli_knowledge_source_worker import (
    COMMON,
    DIGEST,
    PROFILE,
    WORKER,
    Server,
    _run,
)
from tests.unit.test_cli_knowledge_source_worker import posted as posted  # the fixture

_COPIES = (
    "Sources that read through this account have stopped; their stored copies are kept,"
    " are not served, and are removed when the source is retired."
)
_SENTENCES = {
    "none": "You have no account on this profile here; nothing changed.",
    "deleted": "Disconnected. The stored token was deleted.",
    "kept": "Disconnected. The credential stays with your operator: ask them to delete it.",
    "pending": (
        "Loom has stopped reading. The worker has not confirmed the deletion yet:"
        " run the command again."
    ),
}


@pytest.mark.parametrize("credential", list(_SENTENCES))
@pytest.mark.parametrize("copies", ["none", "kept"])
def test_each_word_prints_its_sentence(
    posted: Server, capsys: pytest.CaptureFixture[str], credential: str, copies: str
) -> None:
    posted.answer = {"status": "ok", "accounts": 1, "credential": credential, "copies": copies}
    code = _run(["worker-disconnect", *COMMON, *PROFILE])
    # `pending` is not success: the worker's half is still to do.
    assert code == (1 if credential == "pending" else 0)
    assert posted == [
        {
            "op": "knowledge.source.worker_disconnect",
            "body": {
                "org": "acme",
                "namespace": "docs",
                "worker_id": WORKER,
                "profile_digest": DIGEST,
            },
            "timeout": None,
        }
    ]
    printed = capsys.readouterr()
    expected = [_SENTENCES[credential]] + ([_COPIES] if copies == "kept" else [])
    assert printed.out.splitlines() == expected and printed.err == ""


@pytest.mark.parametrize("status", ["denied", "overloaded", "unavailable"])
def test_a_status_other_than_ok_prints_the_status_and_exits_one(
    posted: Server, capsys: pytest.CaptureFixture[str], status: str
) -> None:
    answer: dict[str, Any] = {"status": status, "accounts": 0, "credential": "none"}
    posted.answer = {**answer, "copies": "none"}
    assert _run(["worker-disconnect", *COMMON, *PROFILE]) == 1
    printed = capsys.readouterr()
    # No sentence of a disconnect: nothing was disconnected.
    assert printed.out == ""
    assert printed.err.strip() == f"knowledge.source.worker_disconnect → {status}"


def test_the_command_takes_no_connection_and_no_person(posted: Server) -> None:
    for flag in ("--connection-id", "--reader"):
        with pytest.raises(SystemExit):
            _run(["worker-disconnect", *COMMON, *PROFILE, flag, "x"])
    assert posted == []
