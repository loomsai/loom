"""`loom knowledge source assign` switching who reads a source's copies, and the access
counts `list` names: what each run sends, prints and exits with, against a fake server."""

from __future__ import annotations

import argparse
import json
import shlex
from typing import Any

import pytest

from server.cli import knowledge_source as cli

HASH = "c3" * 32
ASSIGN = ["assign", "--namespace", "docs", "--org", "acme", "--name", "notes"]
ASSIGN += ["--worker-subject", "sa:w", "--reader", "pages", "--ref", "notes-1"]
ASSIGN += ["--generation", "3", "--profile-digest", "ab" * 32, "--selection", "selected"]
ASSIGN += ["--item", "page-1"]
PREVIEW = {
    "name": "notes",
    "source_id": "8f9c0f5e-0b4a-4a43-9a43-7d1f2b6f3e11",
    "created": False,
    "changed": True,
    "access_rule": {"reader_policy": "collection_wide"},
    "stores_copy": True,
    "includes_later_matches": False,
    "item_count": 1,
    "switch": "widen",
    "copies": 7,
    "access_stale": 2,
    "readers": 3,
    "preview_sha256": HASH,
}


def _run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    args = parser.parse_args(["source", *argv, "--server-url", "http://x", "--token", "t"])
    return int(args.func(args))


class _Server:
    """Answers `post_op` as a server would: an assignment refused with `refusal` when one
    is set, and a preview answered `PREVIEW`. Keeps each request."""

    def __init__(self, refusal: dict[str, Any] | None = None) -> None:
        self.refusal = refusal
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, url: str, op: str, request: dict[str, Any], *_: Any) -> Any:
        self.requests.append((op, request))
        if op == "knowledge.source.worker_assign_preview":
            return 200, dict(PREVIEW)
        if self.refusal is not None:
            return 409, {"detail": self.refusal}
        return 200, {"name": "notes", "source_id": PREVIEW["source_id"], "switch": "widen"}


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> _Server:
    fake = _Server()
    monkeypatch.setattr(cli, "post_op", fake)
    return fake


def test_a_widening_without_its_hash_prints_the_preview_and_the_confirming_command(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a widening refused `preview_required` exits other than 2, prints the
    refusal before what it widens, does not print the preview as JSON, or prints a
    confirming command that does not send the same flags and the preview's hash. The one
    assignment sent was refused, so nothing is written."""
    server.refusal = {
        "code": "PRECONDITION_FAILED",
        "message": "widening needs a preview",
        "reason": "preview_required",
    }
    assert _run([*ASSIGN, "--access", "namespace"]) == 2
    out, err = capsys.readouterr()
    assert [op for op, _ in server.requests] == [
        "knowledge.source.worker_assign",
        "knowledge.source.worker_assign_preview",
    ]
    assert "preview_sha256" not in server.requests[1][1]
    assert json.loads(out)["preview_sha256"] == HASH
    lines = err.splitlines()
    assert lines[0] == (
        "This widens who reads the copies: every reader of docs reads them once you confirm."
    )
    assert "Copies now: 7, 2 with a list past its bound." in lines
    assert "Live grants on the namespace: 3." in lines
    assert "Read by: every reader of the namespace." in lines
    assert "PRECONDITION_FAILED" not in err
    (confirm,) = [line for line in lines if line.startswith("To confirm: ")]
    words = shlex.split(confirm.removeprefix("To confirm: "))
    assert words[:5] == ["loom", "knowledge", "source", "assign", "--namespace"]
    assert words[words.index("--preview-sha256") + 1] == HASH
    assert words[words.index("--access") + 1] == "namespace"
    assert words[words.index("--item") + 1] == "page-1"


def test_a_changed_preview_says_to_preview_again_and_exits_2(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the hash is not sent, when a `preview_changed` refusal exits other
    than 2, or when it prints anything but the sentence that asks for a new dry run."""
    server.refusal = {
        "code": "PRECONDITION_FAILED",
        "message": "changed",
        "reason": "preview_changed",
    }
    assert _run([*ASSIGN, "--access", "namespace", "--preview-sha256", HASH]) == 2
    assert server.requests[0][1]["preview_sha256"] == HASH
    assert len(server.requests) == 1
    assert capsys.readouterr().err.strip() == (
        "what the change does has changed since its preview; run it again with --dry-run"
    )


def test_another_refusal_prints_its_line_and_exits_1(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a refusal other than a widening's is read as one."""
    server.refusal = {"code": "SOURCE_RETIRING", "message": "still being retired"}
    assert _run([*ASSIGN, "--access", "mirrored"]) == 1
    assert len(server.requests) == 1
    assert "SOURCE_RETIRING" in capsys.readouterr().err


def test_a_dry_run_prints_the_switch_and_its_hash(
    server: _Server, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when a dry run of a widening does not name it, its counts and its hash, or
    does not exit 0; and when an assign without --access sends one."""
    assert _run([*ASSIGN, "--access", "namespace", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "This widens who reads the copies" in out
    assert f"preview_sha256: {HASH}" in out
    assert "--preview-sha256" in out and "Nothing was written." in out
    assert _run([*ASSIGN, "--dry-run"]) == 0
    assert "access" not in server.requests[-1][1]


def test_the_access_lines_name_each_non_zero_count() -> None:
    """Fails when a line names a zero or absent count, or a source with none."""
    sources = [
        {"name": "notes", "access_stale": 4, "access_missing": 2, "withheld_n1": 1},
        {"name": "decks", "access_stale": 0, "access_missing": 3, "withheld_n1": 0},
        {"name": "wiki", "access_stale": 0, "access_missing": 0, "withheld_n1": 0},
        {"name": "plain"},
    ]
    assert cli._access_lines(sources) == [
        "notes: 4 copies withheld because their access list is older than its bound; "
        "2 documents not stored because they have no list; 1 kept back by the worker",
        "decks: 3 documents not stored because they have no list",
    ]
