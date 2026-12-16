"""When the server CLI declares session protection, which requests carry the header,
what an undeclared or a marked answer prints, and `loom knowledge source live`."""

from __future__ import annotations

import argparse
import io
import json
import sys
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from server.cli import _client, shell
from server.cli import knowledge_source as cli
from tests.unit.cli_declaration_cases import CASES, HINT
from tests.unit.transcript_fakes import Server as TranscriptServer
from tests.unit.transcript_source_fixtures import clean_client_env, write_claude_session

HEADER = "X-loom-session-protection"  # as urllib stores a header's name
COMMON = ["--namespace", "docs", "--org", "acme", "--server-url", "http://x", "--token", "t"]
LIVE = ["live", *COMMON, "--name", "wiki", "--resource", "doc:one"]
DOCUMENT = {
    "source_id": "3b0c9e1a-7d2f-4a6b-8c5d-9e0f1a2b3c4d",
    "resource_id": "doc:one",
    "uri": "loom-source://wiki/doc:one",
    "source_link": "https://wiki.example.test/one",
    "fetched_at": 1,
    "title": "Runbook",
    "text": "Restart the queue.\nThen check the lag.",
    "mime_type": "text/plain",
}


class Stream(io.StringIO):
    """A text stream that answers `isatty()` as told."""

    def __init__(self, terminal: bool) -> None:
        super().__init__()
        self.terminal = terminal

    def isatty(self) -> bool:
        return self.terminal


def _streams(
    monkeypatch: pytest.MonkeyPatch, out: bool, err: bool = False, env: dict[str, str] | None = None
) -> tuple[Stream, Stream]:
    """Standard output and error replaced, each a terminal or not, and only `env` of the
    variables a declaration reads."""
    for name in ("LOOM_SESSION_PROTECTION", "LOOM_CLIENT_ID", "LOOM_WORKLOAD_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("LOOM_WORKLOAD_TOKEN_FILE", raising=False)
    for name, value in (env or {}).items():
        monkeypatch.setenv(name, value)
    stdout, stderr = Stream(out), Stream(err)
    monkeypatch.setattr(sys, "stdout", stdout)
    monkeypatch.setattr(sys, "stderr", stderr)
    return stdout, stderr


class _Resp:
    def __init__(self, body: dict[str, Any]) -> None:
        self.status, self.body = 200, body

    def __enter__(self) -> _Resp:
        return self

    def __exit__(self, *a: Any) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(self.body).encode()


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Every request that reaches `urlopen`, each answered `{"status": "ok"}`."""
    requests: list[Any] = []

    def _urlopen(req: Any, timeout: float = 0) -> _Resp:
        requests.append(req)
        return _Resp({"status": "ok"})

    monkeypatch.setattr(urllib.request, "urlopen", _urlopen)
    return requests


class Server(list[dict[str, Any]]):
    """The op calls a command sends, each answered HTTP 200 with `answer`."""

    answer: dict[str, Any] = {"status": "ok"}


@pytest.fixture
def posted(monkeypatch: pytest.MonkeyPatch) -> Server:
    server = Server()
    monkeypatch.setattr(cli, "connect", lambda args: (args.token, "flag"))

    def _post(
        base: str, op: str, body: dict[str, Any], token: str, timeout: float | None = None
    ) -> tuple[int, dict[str, Any]]:
        server.append({"op": op, "body": body})
        return 200, server.answer

    monkeypatch.setattr(cli, "post_op", _post)
    return server


def _run(argv: list[str]) -> int:
    parser = argparse.ArgumentParser()
    cli.register_knowledge_source_cli(parser.add_subparsers())
    args = parser.parse_args(["source", *argv])
    return int(args.func(args))


@pytest.mark.parametrize(
    ("out", "err", "env", "expected"), [case[1:] for case in CASES], ids=[c[0] for c in CASES]
)
def test_the_declaration_follows_the_table(
    monkeypatch: pytest.MonkeyPatch, out: bool, err: bool, env: dict[str, str], expected: bool
) -> None:
    """Fails when `declares()` differs from a row: a piped call or a workload agent that
    declares, a value other than `v1` that declares, or standard error deciding."""
    _streams(monkeypatch, out, err)
    assert _client.declares(env, Stream(out)) is expected
    # The process's own streams and environment give the same answer.
    _streams(monkeypatch, out, err, env)
    assert _client.declares() is expected


def test_an_output_that_cannot_be_asked_does_not_declare() -> None:
    class Closed:
        def isatty(self) -> bool:
            raise ValueError("I/O operation on closed file")

    assert _client.declares({}, Closed()) is False  # type: ignore[arg-type]
    assert _client.declares({}, object()) is False  # type: ignore[arg-type]


def test_the_header_is_sent_exactly_when_the_call_declares(
    monkeypatch: pytest.MonkeyPatch, sent: list[Any]
) -> None:
    """Fails when a request of the shared client lacks the header at a terminal, or
    carries it with standard output piped."""
    _streams(monkeypatch, out=True)
    assert _client._headers("t")["X-Loom-Session-Protection"] == "v1"
    _client.get_json("http://x/v1/health", "t")
    _client.post_json("http://x/v1/a.b", {}, "t")
    _client.post_bytes("http://x/v1/knowledge.upload", b"x", "t")
    _client.post_op("http://x", "a.b", {}, "t")
    assert [req.get_header(HEADER) for req in sent] == ["v1"] * 4
    assert sent[2].get_header("Content-type") == "application/octet-stream"
    del sent[:]
    _streams(monkeypatch, out=False, err=True)
    assert "X-Loom-Session-Protection" not in _client._headers("t")
    _client.get_json("http://x/v1/health", "t")
    _client.post_json("http://x/v1/a.b", {}, "t")
    _client.post_bytes("http://x/v1/knowledge.upload", b"x", "t")
    _client.post_op("http://x", "a.b", {}, "t")
    assert [req.get_header(HEADER) for req in sent] == [None] * 4


@pytest.mark.parametrize("kind", ["json", "jsonl", "undo"])
@pytest.mark.parametrize("env", [{}, {"LOOM_SESSION_PROTECTION": "v1"}], ids=["terminal", "v1"])
def test_transcript_ingest_never_declares(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, env: dict[str, str], kind: str
) -> None:
    """Fails when `ingest-transcript` sends the header: it posts stored session text, so
    a deployment with mirrored sources on must keep refusing it. Covers a `.json` file
    (one append), a `.jsonl` session (capabilities, the run ledger, the import) and
    `--undo` (capabilities, the undo)."""
    home = clean_client_env(monkeypatch, tmp_path)
    _streams(monkeypatch, out=True, err=True, env=env)
    server = TranscriptServer()
    server.undo_answers = [(200, {}, {"turns_removed": 1, "threads": 1, "more": False})]
    monkeypatch.setattr(urllib.request, "urlopen", server.urlopen)
    args = argparse.Namespace(
        server_url="http://x",
        token="t",
        org="o",
        namespace="n",
        agent="a",
        thread_id=None,
        file=None,
        undo="",
        dry_run=False,
    )
    if kind == "json":
        args.file = str(tmp_path / "chat.json")
        Path(args.file).write_text(json.dumps([{"role": "user", "content": "hi"}]))
    elif kind == "jsonl":
        args.file = str(write_claude_session(home, "s1", [("user", "hi"), ("assistant", "ok")]))
    else:
        args.undo = "imp_0123456789abcdef"
    assert _client.declares() is True
    assert shell._cmd_ingest_transcript(args) == 0
    ops = [op for op, _ in server.requests]
    if kind == "json":
        assert ops == ["conversation.append"]
    elif kind == "jsonl":
        assert set(ops) == {"run.list", "ops.capabilities", "conversation.import"}
        assert ops.count("conversation.import") == 2
    else:
        assert ops == ["ops.capabilities", "conversation.undo_import"]
    for headers in server.headers:
        assert HEADER not in headers
        assert headers["Authorization"] == "Bearer t"


@pytest.mark.parametrize("status", ["denied", "unavailable"])
def test_an_undeclared_denied_answer_prints_the_hint(
    monkeypatch: pytest.MonkeyPatch, posted: Server, status: str
) -> None:
    """Fails when a piped call answered `denied` or `unavailable` does not say why after
    its status line, or when a declared call or an `ok` answer prints the hint."""
    assert _client.UNDECLARED_HINT == HINT
    posted.answer = {"status": status}
    _, err = _streams(monkeypatch, out=False, err=True)
    assert _run(["worker-accounts", *COMMON]) == 1
    assert err.getvalue().splitlines() == [f"knowledge.source.worker_accounts → {status}", HINT]
    _, err = _streams(monkeypatch, out=False)
    assert _run(LIVE) == 1
    assert err.getvalue().splitlines() == [f"knowledge.source.live → {status}", HINT]
    _, err = _streams(monkeypatch, out=True)
    assert _run(["worker-accounts", *COMMON]) == 1
    assert err.getvalue().splitlines() == [f"knowledge.source.worker_accounts → {status}"]
    posted.answer = {"status": "ok"}
    _, err = _streams(monkeypatch, out=False)
    assert _run(["worker-accounts", *COMMON]) == 0
    assert err.getvalue() == ""
    posted.answer = {"status": "stale"}
    _, err = _streams(monkeypatch, out=False)
    assert _run(["worker-accounts", *COMMON]) == 1
    assert HINT not in err.getvalue()


def test_a_marked_answer_in_words_says_so_on_standard_error(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when `live` prints a marked document in words without the line that says it
    holds private text, when an unmarked one prints it, or when `--json` drops the
    field or adds the line."""
    posted.answer = {"mirrored": True, "status": "ok", "document": DOCUMENT}
    out, err = _streams(monkeypatch, out=True)
    assert _run(LIVE) == 0
    assert err.getvalue().splitlines() == ["This answer holds text from a private source."]
    assert out.getvalue().splitlines() == [
        "status: ok",
        "title: Runbook",
        "link: https://wiki.example.test/one",
        "",
        "Restart the queue.",
        "Then check the lag.",
    ]
    out, err = _streams(monkeypatch, out=True)
    assert _run([*LIVE, "--json"]) == 0
    assert json.loads(out.getvalue()) == posted.answer and err.getvalue() == ""
    posted.answer = {"status": "ok", "document": {**DOCUMENT, "source_link": None}}
    out, err = _streams(monkeypatch, out=True)
    assert _run(LIVE) == 0
    assert err.getvalue() == "" and "link:" not in out.getvalue()


def test_live_sends_the_source_and_the_resource(
    monkeypatch: pytest.MonkeyPatch, posted: Server
) -> None:
    """Fails when `live` posts another op, drops the source's name or the resource id,
    or sends a field the op does not take."""
    _streams(monkeypatch, out=True)
    assert _run(LIVE) == 0
    assert posted == [
        {
            "op": "knowledge.source.live",
            "body": {"org": "acme", "namespace": "docs", "name": "wiki", "resource_id": "doc:one"},
        }
    ]


@pytest.mark.parametrize("status", ["denied", "unavailable", "timeout", "overloaded"])
def test_live_exits_1_on_a_status_that_is_not_ok(
    monkeypatch: pytest.MonkeyPatch, posted: Server, status: str
) -> None:
    """Fails when a live read that returned no document exits 0, or prints anything but
    its status in words."""
    posted.answer = {"status": status, "document": None}
    out, err = _streams(monkeypatch, out=True)
    assert _run(LIVE) == 1
    assert out.getvalue().splitlines() == [f"status: {status}"]
    assert err.getvalue().splitlines() == [f"knowledge.source.live → {status}"]
