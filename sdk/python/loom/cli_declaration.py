"""When the SDK's `loom` commands declare session protection, and the capsule that keeps
the promise for one command.

The declaration promises that text of a private source reaches nothing the client sends
later on its own. A command is one process and one answer, so its capsule lives in a
private temporary directory that is removed when the command ends. The rule and the hint
are the ones of the server package's commands; a test holds the two copies equal, since
the SDK imports nothing from the server.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator, Mapping
from typing import Any, TextIO

from loom.session_protection import SessionProtection, SessionProtectionUnavailable

# What a call that declared no session protection says after a refusal for want of one.
HINT = (
    "This call declared no session protection (its output is not a terminal, it runs as a "
    "workload agent, or LOOM_SESSION_PROTECTION holds another value). A host that enforces "
    "session protection sets LOOM_SESSION_PROTECTION=v1."
)
# The same, for a command the rule let declare on a machine that cannot keep a capsule.
NO_STATE_HINT = (
    "This call declared no session protection: its state could not be created on this machine."
)
# What a declaring command says when its capsule withheld an answer it could not check.
WITHHELD_HINT = (
    "This call declared session protection and the server's answer could not be checked "
    "(a body that is not a JSON object, such as a proxy's error page, cannot be), so it was "
    "withheld. LOOM_SESSION_PROTECTION=0 runs the command without a declaration."
)

# The running command's capsule, and whether one was wanted and could not be created.
_capsule: SessionProtection | None = None
_no_state = False


def workload_agent(env: Mapping[str, str] | None = None) -> bool:
    """Whether the command runs as a workload agent: `LOOM_CLIENT_ID` with a workload token
    (`LOOM_WORKLOAD_TOKEN` or `LOOM_WORKLOAD_TOKEN_FILE`)."""
    environ = os.environ if env is None else env
    return bool(
        environ.get("LOOM_CLIENT_ID")
        and (environ.get("LOOM_WORKLOAD_TOKEN") or environ.get("LOOM_WORKLOAD_TOKEN_FILE"))
    )


def declares(env: Mapping[str, str] | None = None, stdout: TextIO | None = None) -> bool:
    """Whether this command declares session protection.

    A non-empty `LOOM_SESSION_PROTECTION` is the calling host's decision and decides
    alone: exactly `v1` declares and any other value does not. Without it, standard
    output at a terminal declares, since a person reads it and the process ends with
    nothing left to send; a workload agent (`LOOM_CLIENT_ID` with a workload token) and a
    piped or redirected standard output do not. An output that cannot be asked does not
    declare."""
    environ = os.environ if env is None else env
    chosen = environ.get("LOOM_SESSION_PROTECTION", "")
    if chosen:
        return chosen == "v1"
    out = sys.stdout if stdout is None else stdout
    try:
        terminal = out.isatty()
    except (AttributeError, OSError, ValueError):
        return False
    return terminal is True and not workload_agent(environ)


@contextlib.contextmanager
def scope() -> Iterator[None]:
    """Hold one command's capsule: created when the command declares, in a directory
    only this user reads, and removed with it when the command ends or fails. A machine
    that cannot keep a capsule leaves the command undeclared."""
    global _capsule, _no_state
    if not declares():
        yield
        return
    directory = ""
    try:
        try:
            directory = tempfile.mkdtemp(prefix="loom-session-protection-")
            _capsule = SessionProtection.create(base=directory)
        except (SessionProtectionUnavailable, OSError):
            _no_state = True
        yield
    finally:
        _capsule, _no_state = None, False
        if directory:
            shutil.rmtree(directory, ignore_errors=True)


def agent_options() -> dict[str, Any]:
    """The `Agent` options of a command: the capsule and the declaration inside a
    declaring scope, nothing otherwise."""
    if _capsule is None:
        return {}
    return {"session_protection": _capsule, "declare_session_protection": True}


def _undeclared() -> str:
    if _capsule is not None:
        return ""
    return NO_STATE_HINT if _no_state else HINT


def refusal_hint(code: str) -> str:
    """The line an undeclared command prints after a refusal with `code`, or ""."""
    return _undeclared() if code == "SESSION_PROTECTION_REQUIRED" else ""


def answer_hint(op: str, answer: Any) -> str:
    """The line an undeclared command prints after `op`'s answer, or "": a worker
    source operation answers a client that sent no declaration `denied`. `op` is the
    operation's name or its `/v1/` path."""
    op = op.removeprefix("/v1/")
    if op != "knowledge.source.live" and not op.startswith("knowledge.source.worker_"):
        return ""
    status = answer.get("status") if isinstance(answer, dict) else None
    return _undeclared() if status in ("denied", "unavailable") else ""
