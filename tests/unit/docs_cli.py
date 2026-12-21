"""What the `loom docs` command tests share: a scripted server the SDK's transport talks
to, the session the commands run under, a person at a terminal, and a git checkout."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom import cli
from loom.ops import OPS
from loom.token import decode_token_claims

Reply = dict[str, Any] | tuple[int, dict[str, Any]]
BASE_URL = "http://example.invalid"
# Where the server says a call from the token that names no namespace lands.
DEFAULT_ROUTE = "/v1/me/default-namespace"


def default_namespace_reply(request: httpx.Request) -> httpx.Response:
    """What `DEFAULT_ROUTE` answers for the request's bearer: its first named claim, as the
    server picks for a list token that may write there, else none."""
    bearer = request.headers.get("Authorization", "").removeprefix("Bearer ")
    claims = decode_token_claims(bearer)
    named = [ns for ns in (claims.namespaces if claims else ()) if ns != "*"]
    org = (claims.org if claims else None) or ""
    return httpx.Response(
        200, json={"org": org, "namespace": named[0] if named else "", "readable": []}
    )


class ScriptedServer:
    """Answers each op with the next of its scripted replies (`knowledge_update_metadata=`
    for `knowledge.update_metadata`), an op with none left with the 404 of a missing
    route, but namespace.get as the server answers a namespace with no registration, and
    keeps the bodies sent."""

    def __init__(self, **replies: list[Reply]) -> None:
        ops = {op.replace(".", "_"): op for op in OPS}
        self.replies = {ops[name]: list(r) for name, r in replies.items()}
        self.bodies: dict[str, list[dict[str, Any]]] = {}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == DEFAULT_ROUTE:
            return default_namespace_reply(request)
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        self.bodies.setdefault(op, []).append(body)
        if not self.replies.get(op):
            if op == "namespace.get":
                return httpx.Response(200, json={"found": False, "namespace": body["namespace"]})
            return httpx.Response(404, json={"detail": "Not Found"})
        reply = self.replies[op].pop(0)
        status, answer = reply if isinstance(reply, tuple) else (200, reply)
        return httpx.Response(status, json=answer)

    def sent(self, op: str) -> list[dict[str, Any]]:
        return self.bodies.get(op, [])


class NoRepository(ScriptedServer):
    """A server that knows no repository: `code.repos` lists none, and `knowledge.covering`
    and `knowledge.list` answer the check of an unknown repository, which names the `repo`
    sent in the server's words. Any other op answers as scripted."""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = request.url.path.removeprefix("/v1/")
        body = json.loads(request.content)
        ref = body.get("repo") or ""
        note = f"{ref}: not checked: unknown to this server, or you cannot read it"
        check = {"repo": ref, "state": "not_checked", "reason": "unknown", "note": note}
        covering = {"repo": ref, "code_namespace": "", "rows": [], "total": 0, "checked": check}
        answers: dict[str, dict[str, Any]] = {
            "code.repos": {"repos": []},
            "knowledge.covering": covering,
            "knowledge.list": {"rows": [], "checked": [check] if ref else [], "next_cursor": None},
        }
        if op not in answers:
            return super().__call__(request)
        self.bodies.setdefault(op, []).append(body)
        return httpx.Response(200, json=answers[op])


# The parts of the user info `ci:made-up@`, which a test puts before the host of an origin.
USER_INFO_MARKS = ("ci:", "ci@", "made-up")


def holds_user_info(server: ScriptedServer, *texts: str) -> bool:
    """Whether a body `server` was sent, or one of `texts`, holds a part of the user info
    `ci:made-up@`."""
    said = (json.dumps(server.bodies), *texts)
    return any(mark in text for text in said for mark in USER_INFO_MARKS)


Wire = Callable[[ScriptedServer], ScriptedServer]


def docs(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    """Run `loom docs <args>` in org acme; its exit code, standard output and error."""
    code = cli.main(["docs", *args, "--org", "acme"])
    printed = capsys.readouterr()
    return code, printed.out, printed.err


def token(*namespaces: str, roles: tuple[str, ...] = ("writer",)) -> str:
    """An unsigned bearer token naming `namespaces` and `roles`: the CLI reads its claims
    and never checks the signature."""
    claims = {"sub": "dana", "org": "acme", "namespaces": list(namespaces), "roles": list(roles)}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"e30.{payload}.sig"


def wiring(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Wire:
    """The session the commands run under, outside any checkout, with the saved stale
    and drafts listings under `tmp_path`; the function that points the transport at a server."""
    for name in ("LOOM_PROFILE", "LOOM_MENTOR_BRIEF", "LOOM_AUTO_RUN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("LOOM_BASE_URL", BASE_URL)
    monkeypatch.setenv("LOOM_API_KEY", "private-bearer")
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
    monkeypatch.setattr("loom.cli_docs_marks.STALE_LISTING_FILE", tmp_path / "docs-stale.json")
    monkeypatch.setattr("loom.cli_docs_review.DRAFTS_LISTING_FILE", tmp_path / "docs-drafts.json")
    outside = tmp_path / "outside"
    outside.mkdir()
    monkeypatch.chdir(outside)
    real_client = httpx.AsyncClient

    def wire(server: ScriptedServer) -> ScriptedServer:
        def client(*args: Any, **kwargs: Any) -> httpx.AsyncClient:
            kwargs["transport"] = httpx.MockTransport(server)
            kwargs.pop("http2", None)
            return real_client(*args, **kwargs)

        monkeypatch.setattr("loom.transport.httpx.AsyncClient", client)
        return server

    return wire


def terminal(monkeypatch: pytest.MonkeyPatch, *answers: str) -> list[str]:
    """A person at a terminal who answers each prompt in turn; the prompts shown."""
    shown: list[str] = []
    replies = iter(answers)

    def ask(prompt: str = "") -> str:
        shown.append(prompt)
        return next(replies)

    monkeypatch.setattr("loom.cli_docs.on_terminal", lambda: True)
    monkeypatch.setattr("loom.cli_docs_marks.on_terminal", lambda: True)
    monkeypatch.setattr("builtins.input", ask)
    return shown


def checkout(root: Path, origin: str, files: dict[str, str]) -> list[str]:
    """A git checkout at `root` whose `origin` is `origin`, one commit per file on `main`;
    the commits, oldest first."""
    env = {**os.environ, "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def git(*args: str) -> str:
        argv = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
        done = subprocess.run(argv, cwd=root, env=env, check=True, capture_output=True, text=True)
        return done.stdout.strip()

    root.mkdir(parents=True)
    git("init", "-q", "-b", "main")
    git("remote", "add", "origin", origin)
    commits = []
    for path, text in files.items():
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text(text)
        git("add", path)
        git("commit", "-q", "-m", path)
        commits.append(git("rev-parse", "HEAD"))
    return commits
