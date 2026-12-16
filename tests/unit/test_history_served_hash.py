"""memory.history answers a version's `content_sha256` as the hash of the value the
version serves: the hash memory.get answers for it as the head, and the one a required
suite's results for a restore of it are recorded under. Under ClickHouse the stored text
of an object can hold a null member the served value drops, and a version written
without a new value (a delete, a retirement) keeps that text, so the hash of the text is
not it. Under Postgres a head serves its stored text."""

from __future__ import annotations

from datetime import datetime

import pytest

from server.core import pg
from server.core.hashing import served_content_sha256, sha256_value, sha256_value_json
from server.memory.app import curation
from server.memory.app.past_time import HistoryGuard
from server.memory.domain import suite_gate
from server.memory.store.history import HistoryVersion

# The text memory.set stores for {"window": "Tue and Thu", "owner": None}, and the JSON
# column of the same row, which holds no null member.
TEXT = '{"window": "Tue and Thu", "owner": null}'
COLUMN = '{"window":"Tue and Thu"}'
GUARD = HistoryGuard(memory_key="k", hidden=frozenset(), anonymized={}, refused_rows=frozenset())


def _hash(value: str, value_json: str) -> str:
    version = HistoryVersion.from_row(
        {
            "memory_id": "m",
            "version": 7,
            "value": value,
            "value_json": value_json,
            "confidence": 1.0,
            "source_trace": "",
            "created_at": datetime(2026, 1, 1),
            "tombstoned_at": datetime(2026, 1, 2),
        }
    )
    return curation.history_row(version, GUARD).content_sha256


def test_an_object_with_a_null_member_answers_the_hash_it_serves() -> None:
    sha = _hash(TEXT, COLUMN)
    # memory.get serves the object without the member.
    assert sha == served_content_sha256({"window": "Tue and Thu"})
    # A restore carries the version's text and column; the suite gate hashes its row.
    assert sha == suite_gate.served_hash({"value": TEXT, "value_json": COLUMN})
    assert sha != sha256_value_json(TEXT)


def test_under_postgres_the_object_answers_the_hash_of_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A Postgres head serves the text, null member included; the history's JSON column
    # is ClickHouse's copy of it.
    monkeypatch.setattr(pg, "enabled", lambda: True)
    assert _hash(TEXT, COLUMN) == served_content_sha256({"window": "Tue and Thu", "owner": None})


def test_a_string_answers_the_hash_of_its_text() -> None:
    assert _hash('"Deploys run on Tuesday."', "{}") == sha256_value("Deploys run on Tuesday.")
