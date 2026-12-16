"""The repository, the coding-agent client and the line of work a request comes from.

The coding-agent plugins send ``X-Loom-Repo: repo:<10 hex>``, the tag of the checkout's
repository (`server.code.domain.index.remote.repo_tag`), and ``X-Loom-Client``,
``claude-code`` or ``codex``. The transport publishes both on per-request ContextVars, as
it does the code scope (`server.code.domain.scope`); the serving paths read them to leave
out the memories that repository's instruction files already carry for that client
(`server.memory.app.instruction_hide`). A missing or malformed header reads as "", and
then nothing is left out. A search whose hits are not served to the agent runs under
`without_request_repo`.

``X-Loom-Lineage`` (the session lineage) and ``X-Loom-Branch`` (the checkout's branch,
none on the default branch) name the line of work the automatic surfaces serve scoped
rows on (`server.memory.app.serve_line`). A missing or malformed one reads as "", which
serves no row scoped to a session or a branch.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

from server.memory.domain.fact_scope import normalize_branch

_REPO = re.compile(r"^repo:([0-9a-f]{10})$")
# A letter or digit first: `-`, the identity's "none", would put every session row
# written under no session on the line.
_LINEAGE = re.compile(r"^[a-z0-9][a-z0-9_.:-]{0,127}$")
_CLIENTS = frozenset({"claude-code", "codex"})

# One ContextVar each, so a reader of the repository alone never sees the client.
_REQUEST_REPO: ContextVar[str] = ContextVar("loom_request_repo", default="")
_REQUEST_CLIENT: ContextVar[str] = ContextVar("loom_request_client", default="")
_REQUEST_LINEAGE: ContextVar[str] = ContextVar("loom_request_lineage", default="")
_REQUEST_BRANCH: ContextVar[str] = ContextVar("loom_request_branch", default="")


def parse_request_repo(value: object) -> str:
    """``repo:<10 hex>`` → the 10 hex digits; "" for anything else."""
    match = _REPO.match(str(value or "").strip())
    return match.group(1) if match else ""


def set_request_repo(value: object) -> Token[str]:
    """Publish the request's repository (parsed; "" when absent or malformed)."""
    return _REQUEST_REPO.set(parse_request_repo(value))


def current_request_repo() -> str:
    """The 10 hex digits of the request's repository; "" when it named none."""
    return _REQUEST_REPO.get()


@contextmanager
def without_request_repo() -> Iterator[None]:
    """Run the block as a request that names no repository, so nothing is left out: for a
    search that picks the rows a write acts on, or the evidence Loom's own model reads,
    which never saw the instruction file."""
    token = _REQUEST_REPO.set("")
    try:
        yield
    finally:
        _REQUEST_REPO.reset(token)


def parse_request_client(value: object) -> str:
    """``claude-code`` or ``codex`` (any letter case); "" for anything else."""
    client = str(value or "").strip().lower()
    return client if client in _CLIENTS else ""


def set_request_client(value: object) -> Token[str]:
    """Publish the request's client (parsed; "" when absent or unknown)."""
    return _REQUEST_CLIENT.set(parse_request_client(value))


def current_request_client() -> str:
    """``claude-code``, ``codex``, or "" when the request named neither."""
    return _REQUEST_CLIENT.get()


def parse_request_lineage(value: object) -> str:
    """A session lineage id, trimmed and lowercased; "" when it does not fit
    `[a-z0-9][a-z0-9_.:-]{0,127}`."""
    lineage = str(value or "").strip().lower()
    return lineage if _LINEAGE.match(lineage) else ""


def set_request_lineage(value: object) -> Token[str]:
    """Publish the request's session lineage (parsed; "" when absent or malformed)."""
    return _REQUEST_LINEAGE.set(parse_request_lineage(value))


def current_request_lineage() -> str:
    """The request's session lineage; "" when it named none."""
    return _REQUEST_LINEAGE.get()


def set_request_branch(value: object) -> Token[str]:
    """Publish the request's branch (`fact_scope.normalize_branch`; "" when absent or
    malformed)."""
    return _REQUEST_BRANCH.set(normalize_branch(value))


def current_request_branch() -> str:
    """The request's branch; "" when it named none."""
    return _REQUEST_BRANCH.get()
