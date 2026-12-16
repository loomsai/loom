"""Where a repair walk stands, and the slice of `loom.memory` one of its steps reads.

The embedding worker's orphan scan and the entity extractor's backlog read walk
`loom.memory` one org at a time, in slices of its sort key, each worker under its own
cursor in `loom.worker_status`. A slice is the keys of one org after `after` up to and
including `upto`, in the key order `(namespace, agent, user_id, session_id, memory_key)`
that follows the org in the table's sort key.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# The sort key of loom.memory after its org.
SLICE_COLUMNS = ("namespace", "agent", "user_id", "session_id", "memory_key")

Key = tuple[str, str, str, str, str]


def key_of(row: Mapping[str, Any]) -> Key:
    """The slice key of a row that carries the five columns."""
    return (
        str(row["namespace"]),
        str(row["agent"]),
        str(row["user_id"]),
        str(row["session_id"]),
        str(row["memory_key"]),
    )


@dataclass(frozen=True)
class KeySlice:
    """The keys of `org` above `after` (None: from its first key) up to and including
    `upto` (None: to its last key)."""

    org: str
    after: Key | None
    upto: Key | None


@dataclass(frozen=True)
class Position:
    """A walk that began at `started` (Unix seconds) and has finished every key up to
    `key` in `org`, or the whole of `org` when `key` is None; every org, the walk ended,
    when `org` is None. `passed` counts the distinct keys of the key's agent (its
    namespace and agent) up to and including `key`."""

    started: int
    org: str | None
    key: Key | None = None
    passed: int = 0


def cursor_text(position: Position | None) -> str:
    """The cursor as the status row stores it: `[started, org, namespace, agent, passed]`
    while the walk is inside an org, `[started, org]` once the org is finished, `[started]`
    once the walk ended, and `[]` for no walk. It never names a user, session or memory
    key, which would outlive an erasure of that user: a pass that resumes from it finds
    its key again as the agent's `passed`-th."""
    if position is None:
        return "[]"
    parts: list[object] = [position.started]
    if position.org is not None:
        parts.append(position.org)
    if position.key is not None:
        parts += [*position.key[:2], position.passed]
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def parse_cursor(text: str) -> Position | None:
    """The position `text` stores; None for no walk (`''` or `[]`). Inside an org, the key
    is the agent's with an empty user, session and memory key, which sorts before every
    key of the agent, until the walk finds the agent's `passed`-th key. Raises ValueError
    for a text `cursor_text` did not write, such as one cut short."""
    if text in ("", "[]"):
        return None
    parts = json.loads(text)
    if not isinstance(parts, list) or len(parts) not in (1, 2, 5):
        raise ValueError(f"not a repair walk cursor: {text[:80]!r}")
    started, *names = parts
    passed = names.pop() if len(names) == 4 else 0
    if (
        type(started) is not int
        or type(passed) is not int
        or passed < 0
        or not all(isinstance(p, str) for p in names)
    ):
        raise ValueError(f"not a repair walk cursor: {text[:80]!r}")
    if not names:
        return Position(started, None)
    org, *agent = names
    if not agent:
        return Position(started, org)
    return Position(started, org, (agent[0], agent[1], "", "", ""), passed)
