"""Nothing edited after a record time shows in a read at that time, on every op that
takes `known_as_of`.

One small driver an op: it writes content that holds a first marker, edits it to hold a
second one, and calls the op with a record time between the two. The second marker must
appear nowhere in the answer, and an op that returns content must return the first. The
table has one driver for each op whose input has `known_as_of`
(`tests/unit/test_time_fields_registry.py` compares it with the registry), so an op
added later that takes the field has no driver until one is written for it.

Rows are written with stamps hours in the past, straight into the store or through the
server, so the time asked lies outside the settle window.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration import test_past_time_records as records
from tests.integration._skills import Space
from tests.integration.test_past_time_get import AGENT, _memory_id, _put
from tests.integration.test_past_time_skills import _guide, _Skill

pytestmark = pytest.mark.usefixtures("ch_target_required")

FIRST = "marker-alpha-7f3a"
SECOND = "marker-omega-9c1d"
_THEN = f"the launch ships on Tuesday from Berlin {FIRST}"
_LATER = f"the rollout moved to Friday in Lisbon {SECOND}"
_QUERY = "when does the launch ship"


@dataclass
class _Scene:
    """One org and namespace of a driver, the store, and the three times of its story:
    the first write, the time asked, the edit."""

    space: Space
    ch: Any
    written: datetime
    asked: datetime
    edited: datetime

    @property
    def me(self) -> dict[str, str]:
        return {"org": self.space.org, "namespace": self.space.ns}

    def call(self, op: str, **fields: Any) -> httpx.Response:
        """`op` as an administrator of the namespace, at the time asked."""
        token = self.space.token("sa:time-fields", "admin")
        return self.space.post(op, token, known_as_of=self.asked.isoformat(), **fields)

    def memory(self) -> str:
        """A memory written with the first marker and edited to hold the second."""
        _put(self.ch, self.me, "plan", _THEN, self.written)
        _put(self.ch, self.me, "plan", _LATER, self.edited, created_at=self.written)
        return "plan"


def _memory_get(s: _Scene) -> httpx.Response:
    return s.call("memory.get", agent=AGENT, memory_key=s.memory())


def _memory_bulk_get(s: _Scene) -> httpx.Response:
    return s.call("memory.bulk_get", agent=AGENT, memory_keys=[s.memory()])


def _memory_get_by_id(s: _Scene) -> httpx.Response:
    return s.call("memory.get_by_id", memory_id=_memory_id(s.me, s.memory()))


def _memory_list(s: _Scene) -> httpx.Response:
    s.memory()
    return s.call("memory.list", agent=AGENT)


def _memory_search(s: _Scene) -> httpx.Response:
    s.memory()
    return s.call("memory.search", agent=AGENT, query=_QUERY)


def _memory_search_trace(s: _Scene) -> httpx.Response:
    s.memory()
    return s.call("memory.search_trace", agent=AGENT, query=_QUERY)


def _memory_ask(s: _Scene) -> httpx.Response:
    s.memory()
    return s.call("memory.ask", agent=AGENT, query=_QUERY)


def _search_query(s: _Scene) -> httpx.Response:
    s.memory()
    return s.call("search.query", query=_QUERY)


def _history_coverage(s: _Scene) -> httpx.Response:
    s.memory()
    return s.call("namespace.history_coverage")


def _record_query(s: _Scene) -> httpx.Response:
    old = records._record(s.ch, s.me, "svc/x", {"owner": FIRST}, s.written)
    records._replace(
        s.ch, s.me, "svc/x", (old, {"owner": FIRST}, s.written), {"owner": SECOND}, s.edited
    )
    return s.call("memory.record.query", schema_name=records.SCHEMA)


def _definitions_list(s: _Scene) -> httpx.Response:
    key = "definition/arr"
    records._definition(s.ch, s.me, key, {"term": FIRST, "body": "Revenue."}, s.written)
    records._definition(s.ch, s.me, key, {"term": SECOND, "body": "Revenue."}, s.edited)
    return s.call("memory.definitions.list")


def _guide_get(s: _Scene) -> httpx.Response:
    _guide(s.space, s.ch, 1, f"Keys: acct/<id>/plan. {FIRST}", s.written)
    _guide(s.space, s.ch, 2, f"Keys: account/<id>/plan. {SECOND}", s.edited)
    return s.call("namespace.guide_get")


def _skill_get(s: _Scene) -> httpx.Response:
    skill = _Skill(s.space, s.ch)
    skill.published(1, s.written - timedelta(hours=1), s.written, f"Deploy by hand. {FIRST}")
    skill.published(2, s.edited - timedelta(minutes=30), s.edited, f"Deploy by tag. {SECOND}")
    return s.call("skill.get", name=skill.name)


def _document(s: _Scene) -> str:
    """A document written through the server with the first marker and written again
    with the second, the time asked in a second neither write shares: documents are
    read at a past time to the second."""
    uri = "doc://time-fields/plan"
    token = s.space.token("sa:time-fields", "admin")
    s.space.ok("knowledge.add", token, source_uri=uri, content=f"Teal giraffes graze. {FIRST}")
    _next_second()
    s.asked = datetime.now(UTC)
    _next_second()
    s.space.ok("knowledge.upsert", token, source_uri=uri, content=f"Ochre herons nest. {SECOND}")
    return uri


def _next_second() -> None:
    """Wait until the clock is in a later second than now."""
    time.sleep(1.05 - time.time() % 1)


def _knowledge_get(s: _Scene) -> httpx.Response:
    return s.call("knowledge.get", source_uri=_document(s))


def _knowledge_search(s: _Scene) -> httpx.Response:
    _document(s)
    return s.call("knowledge.search", query="teal giraffes graze")


@dataclass(frozen=True)
class Driver:
    """How one op is driven: `run` writes, edits and calls it at the time between.
    `content` says the op returns content, so the first marker must be in the answer;
    `refused` names the code of an op that refuses the field."""

    run: Callable[[_Scene], httpx.Response]
    content: bool = True
    refused: str = ""


# One driver for each op whose input has `known_as_of`.
EDITED_SINCE: dict[str, Driver] = {
    "memory.get": Driver(_memory_get),
    "memory.bulk_get": Driver(_memory_bulk_get),
    "memory.get_by_id": Driver(_memory_get_by_id),
    "memory.list": Driver(_memory_list),
    "memory.search": Driver(_memory_search),
    # It scores today's vectors, so it refuses every time field.
    "memory.search_trace": Driver(_memory_search_trace, refused="PAST_TIME_UNSUPPORTED"),
    "memory.ask": Driver(_memory_ask),
    "search.query": Driver(_search_query),
    "memory.record.query": Driver(_record_query),
    "memory.definitions.list": Driver(_definitions_list),
    "knowledge.get": Driver(_knowledge_get),
    "knowledge.search": Driver(_knowledge_search),
    "namespace.guide_get": Driver(_guide_get),
    "skill.get": Driver(_skill_get),
    # It says what a read at the time can answer and returns no content.
    "namespace.history_coverage": Driver(_history_coverage, content=False),
}


@pytest.mark.parametrize("op", sorted(EDITED_SINCE))
def test_edited_since_on_every_past_time_op(
    control_plane_url: str, ch_client: Any, op: str
) -> None:
    """Fails when the marker written after the time asked appears anywhere in the
    answer, or when an op that returns content does not return the marker written
    before it."""
    now = datetime.now(UTC).replace(microsecond=0)
    scene = _Scene(
        Space(control_plane_url, "time-fields"),
        ch_client,
        written=now - timedelta(hours=6),
        asked=now - timedelta(hours=4),
        edited=now - timedelta(hours=2),
    )
    driver = EDITED_SINCE[op]
    answer = driver.run(scene)
    assert SECOND not in answer.text, answer.text
    if driver.refused:
        assert answer.status_code == 422, answer.text
        assert answer.json()["detail"]["code"] == driver.refused
        return
    assert answer.status_code == 200, answer.text
    assert (FIRST in answer.text) is driver.content, answer.text
