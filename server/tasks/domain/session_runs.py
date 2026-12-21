"""The run ids the server keeps for itself, which `run.begin` never hands out: an MCP
session's implicit run, which the transport makes (`server/transport/mcp_runs.py`), a
curator pass's row and the row of a request for the curator's opinions. Also the key a
run row names its session's run under."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any

_SESSION_RUN_ID = re.compile(r"mcp-[0-9a-f]{40}")
# The form `is_session_run_id` takes, for ClickHouse's `match`: a statement binds it.
SESSION_RUN_ID_SQL = "^mcp-[0-9a-f]{40}$"
# `cur-` and the pass's start in epoch seconds: one id a second in a namespace, in
# time order. `[0-9]`, not `\d`, which also takes the digits of other scripts.
_PASS_RUN_ID = re.compile(r"cur-[0-9]{10}")
# `curq-` and the second a request for opinions was filed: a range of its own, past the
# end of the `cur-` prefix (`cur.`), so no read of passes takes a request.
_REQUEST_RUN_ID = re.compile(r"curq-[0-9]{10}")
# The lowest `version` of a pass's row and of a request's: the base plus the server's
# nanosecond clock. A request path writes that clock alone, or less for a session run's
# first begin, and the sum stays under 2^63. A row under an id of either shape with a
# lower version is a caller's, opened on a build that does not reserve the shape, and no
# read of passes or of requests takes it.
PASS_VERSION_BASE = 4_000_000_000_000_000_000
# What a pass's row is filed under. A caller's `run.begin` can name the same agent: the
# id and the version floor make a row a pass, never the label.
PASS_AGENT = "loom-curator"
PASS_ENVIRONMENT = "worker"
PASS_GOAL = "Curator pass (scheduled)"
# A request's row is filed as a pass's is, under a goal of its own.
REQUEST_GOAL = "Curator opinions (on demand)"
# The key of a run row's `metadata` (`loom.agent_runs`) that only the server writes: the
# run of the MCP session the run was opened in, which labels that session's reads.
SESSION_RUN = "session_run"


def session_run_id(org: str, subject: str, session_id: str, pinned_user: str = "") -> str:
    """The implicit run of a token's MCP session: the same for every call and web
    process of the session, and one no token of another subject can make by sending the
    same session id. A token pinned to one end user (`pinned_user`) makes an id that no
    other pin and no token without one makes: the pin is a part of its own in what is
    hashed, so no session id stands in for it."""
    parts = [org, subject, session_id]
    if pinned_user:
        parts.append(pinned_user)
    return "mcp-" + hashlib.sha256(json.dumps(parts).encode()).hexdigest()[:40]


def is_session_run_id(run_id: str) -> bool:
    return _SESSION_RUN_ID.fullmatch(run_id) is not None


def is_pass_run_id(run_id: str) -> bool:
    """Whether `run_id` has the shape of a curator pass's row, which only the server
    writes: no caller opens, closes or grades a run under one, whether or not a row
    holds it."""
    return _PASS_RUN_ID.fullmatch(run_id) is not None


def is_request_run_id(run_id: str) -> bool:
    """Whether `run_id` has the shape of the row of a request for the curator's
    opinions, which only the server writes and no run operation serves.
    `NOT_A_REQUEST` (`server/tasks/store/runs.py`) is the same shape in SQL."""
    return _REQUEST_RUN_ID.fullmatch(run_id) is not None


def is_curator_run_id(run_id: str) -> bool:
    """Whether `run_id` has the shape of a row the curator's worker writes, a pass's or
    a request's: no caller opens, closes or grades a run under one.
    `NOT_A_CURATOR_ROW` (`server/tasks/store/runs.py`) is the same rule in SQL."""
    return is_pass_run_id(run_id) or is_request_run_id(run_id)


def is_reserved_run_id(run_id: str) -> bool:
    """Whether `run_id` is one the server keeps for itself, an MCP session's run or a
    curator's row: no caller addresses one, and none has live state."""
    return is_session_run_id(run_id) or is_curator_run_id(run_id)


def pass_run_id(started_s: int) -> str:
    """The id of the pass that started at `started_s`, in epoch seconds."""
    return f"cur-{started_s:010d}"


def pass_started_s(run_id: str) -> int:
    """The epoch second a pass's id names as its start."""
    return int(run_id.removeprefix("cur-"))


def request_run_id(filed_s: int) -> str:
    """The id of the request filed at `filed_s`, in epoch seconds."""
    return f"curq-{filed_s:010d}"


def request_filed_s(run_id: str) -> int:
    """The epoch second a request's id names as the one it was filed in."""
    return int(run_id.removeprefix("curq-"))


def session_run_of(metadata: Mapping[str, Any]) -> str:
    """The session run a run row names: `metadata.session_run` when it has the form of
    a session run id, else ''.

    The form is not proof that this server wrote the value. A build that does not
    reserve the key stores what a client sends there, lets `run.complete` overwrite it,
    and drops the server's on a begin sent again. An op that serves a run's receipts by
    this value must therefore scope them to what its caller may read itself: the value
    chooses which receipts, never whose. `run.reliance` serves receipts by it, inside
    the namespaces its caller named and may read, and the run's own window."""
    value = metadata.get(SESSION_RUN)
    return value if isinstance(value, str) and is_session_run_id(value) else ""


def ledger_subject(subject: str) -> str:
    """A token subject as `agent_events.subject` records it ("" with no auth)."""
    return "" if subject == "-" else subject
