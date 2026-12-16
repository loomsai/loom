"""A `memory.set` that keeps its key's text and sends no `entities` takes the head's
entities, so the entity extractor does not send the same text to its model again. A 'high'
write takes them too. One that changes the text or sends `entities` stores what it did
before, and the parse-failure mark is not carried. CH-free: the version row is built by
memory.set's phase 6."""

from __future__ import annotations

from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemorySetInput
from server.memory.app import set_commit
from server.memory.app import write as mw
from server.memory.domain.entity_sentinels import NONE_SENTINEL, PARSE_FAILED_SENTINEL
from tests.unit.test_rmt_write_is_typed import _every_column_row

TEXT = "Alice runs service-1 on the staging cluster."
MOVED = "Alice moved service-2 to production."


def _head(entities: list[str], sensitivity: str = "") -> Any:
    return _every_column_row().model_copy(
        update={
            "memory_key": "k",
            "memory_type": "semantic",
            "value": TEXT,
            "content_sha256": sha256_value(TEXT),
            "entities": entities,
            "sensitivity": sensitivity,
        }
    )


def _set_row(head: Any, value: str, *, sensitivity: str = "", **fields: Any) -> dict[str, Any]:
    """The version row memory.set builds over `head` for `value`."""
    inp = MemorySetInput(
        org=head.org,
        namespace=head.namespace,
        agent=head.agent,
        user_id=head.user_id,
        session_id=head.session_id,
        memory_key=head.memory_key,
        memory_type=head.memory_type,
        value=value,
        **fields,
    )
    w = set_commit._SetWrite(input=inp, version=10, retyped_from="", existing=head, expires_at=None)
    w.serialized_value, w.new_sha = f'"{value}"', sha256_value(value)
    w.effective_sensitivity = sensitivity
    mw._set_build_memory_row(w)
    return w.memory_row


@pytest.mark.parametrize("entities", [["alice", "staging cluster"], [NONE_SENTINEL]])
def test_a_set_of_the_heads_text_takes_its_entities(entities: list[str]) -> None:
    row = _set_row(_head(entities), TEXT, tags=["reviewed"])
    assert row["content_sha256"] == sha256_value(TEXT)
    assert row["entities"] == entities


def test_a_set_of_the_heads_text_leaves_a_parse_failure_for_the_worker() -> None:
    """The mark is about the model's replies, not the text: the worker tries again."""
    assert _set_row(_head([PARSE_FAILED_SENTINEL]), TEXT)["entities"] == []


def test_a_set_that_changes_the_text_stores_none() -> None:
    assert _set_row(_head(["alice", "staging cluster"]), MOVED)["entities"] == []


def test_a_set_that_sends_entities_stores_its_own() -> None:
    row = _set_row(_head(["alice", "staging cluster"]), TEXT, entities=["Service-1"])
    assert row["entities"] == ["service-1"]


@pytest.mark.parametrize("was", ["", "high"])
def test_a_high_set_of_the_heads_text_takes_its_entities(was: str) -> None:
    """As `memory.update` and the sensitivity sweep keep them on a row they make 'high'."""
    head = _head(["alice", "staging cluster"], sensitivity=was)
    row = _set_row(head, TEXT, sensitivity="high", tags=["reviewed"])
    assert row["entities"] == ["alice", "staging cluster"]


def test_a_first_write_stores_none() -> None:
    inp = MemorySetInput(org="o", namespace="n", agent="a", memory_key="k", value=TEXT)
    w = set_commit._SetWrite(input=inp, version=1, retyped_from="", existing=None, expires_at=None)
    w.serialized_value, w.new_sha = f'"{TEXT}"', sha256_value(TEXT)
    mw._set_build_memory_row(w)
    assert w.memory_row["entities"] == []
