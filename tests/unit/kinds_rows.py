"""Rows of the kinds of development knowledge for tests, and the table both twins of a row's
state are checked against: `record_kinds.state_value` and `cause_value` in Python, and
`state_sql` and `cause_sql` in ClickHouse (`tests/integration/test_record_kinds_sql.py`)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from server.memory.domain.record_kinds import KindHead

# (memory_type, tags, state_value, cause_value)
TAG_CASES: list[tuple[str, list[str], str, str]] = [
    ("semantic", [], "", ""),
    ("semantic", ["kind-status:refuted", "set-aside:priority"], "", ""),
    ("hypothesis", [], "", ""),
    ("hypothesis", ["kind-status:supported", "kind-status-by:exp:cache-warm"], "", ""),
    (
        "hypothesis",
        ["kind-status:refuted", "kind-status-by:exp:ledger-latency", "kind-status-on:2026-12-14"],
        "refuted",
        "exp:ledger-latency",
    ),
    # Refuted wins over set aside.
    (
        "hypothesis",
        ["kind-status:refuted", "kind-status-by:writer", "set-aside:scope"],
        "refuted",
        "writer",
    ),
    # A status the kind does not know reads its default; tags match in exact case only.
    ("hypothesis", ["kind-status:maybe"], "", ""),
    ("hypothesis", ["Kind-Status:refuted"], "", ""),
    ("requirement", ["kind-status:refuted"], "", ""),
    ("experiment", ["kind-status:refuted"], "", ""),
    (
        "experiment",
        ["set-aside:priority", "set-aside-on:2026-12-15", "set-aside-note:cost of the run"],
        "set_aside",
        "priority\ncost of the run",
    ),
    (
        "requirement",
        ["set-aside:constraint", "set-aside-on:2026-12-15"],
        "set_aside",
        "constraint\n",
    ),
    # A reason the kind does not know reads `other`; a day or note alone sets nothing aside.
    ("experiment", ["set-aside:dropped"], "set_aside", "other\n"),
    ("experiment", ["set-aside-on:2026-12-15", "set-aside-note:cost"], "", ""),
    ("decision", ["decision", "decision:proposed"], "", ""),
    (
        "decision",
        ["decision", "set-aside:premise", "set-aside-note:hyp:ledger-latency"],
        "set_aside",
        "premise\nhyp:ledger-latency",
    ),
]


def row(
    memory_type: str, tags: tuple[str, ...] | list[str] = (), **identity: Any
) -> dict[str, Any]:
    """A memory row of `memory_type` holding `tags`, as a head read returns one."""
    return {
        "memory_id": "11111111-1111-1111-1111-111111111111",
        "namespace": "n",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "hyp:ledger-latency",
        "memory_type": memory_type,
        "tags": list(tags),
        **identity,
    }


def head(memory_type: str, tags: tuple[str, ...] | list[str] = (), **identity: Any) -> KindHead:
    """A `KindHead` of `memory_type` holding `tags`."""
    r = row(memory_type, tags, **identity)
    return KindHead(
        namespace=r["namespace"],
        agent=r["agent"],
        user_id=r["user_id"],
        session_id=r["session_id"],
        memory_key=r["memory_key"],
        memory_id=r["memory_id"],
        memory_type=memory_type,
        tags=tuple(tags),
        actor="human:ana",
        created_at=datetime(2026, 12, 14, tzinfo=UTC),
        version=1,
        sensitivity="",
        text="Ledger writes are slow because of the row lock",
    )
