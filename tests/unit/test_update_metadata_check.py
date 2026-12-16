"""`knowledge.update_metadata check`: false keeps a document out of the content checks
through every later write, true puts it back, null leaves it; a change of the switch
alone writes one metadata version and no text. Over the in-memory document store.

A defect these fail on: a text write, a mirror pass or a sync that turns the switch back
on, or an edit that echoes a switch it did not store."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import KnowledgeUpdateMetadataInput
from server.knowledge.app import writes as kh
from server.knowledge.store import documents
from tests.unit.test_knowledge_delete_looks_again import _upsert
from tests.unit.test_knowledge_write_claims import _Claimed
from tests.unit.test_knowledge_write_overtaken import URI


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Claimed:
    """A document at revision 1, written before the test's write."""
    store = _Claimed(monkeypatch)
    asyncio.run(_upsert("first text"))
    return store


def _metadata(**edit: Any) -> Any:
    body = KnowledgeUpdateMetadataInput(org="o", namespace="n", source_uri=URI, **edit)
    return asyncio.run(kh.handle_knowledge_update_metadata(body))


def test_check_false_sets_check_off_and_echoes(store: _Claimed) -> None:
    out = _metadata(check=False)
    assert (out.outcome, out.updated, out.check) == ("updated", True, False)
    assert store.documents[URI].check_off == 1
    back = _metadata(check=True)
    assert (back.updated, back.check) == (True, True)
    assert store.documents[URI].check_off == 0


def test_null_check_leaves_it(store: _Claimed) -> None:
    _metadata(check=False)
    out = _metadata(title="Renamed")
    assert (out.updated, out.check) == (True, False)
    assert store.documents[URI].check_off == 1
    assert _metadata().check is False  # an edit of nothing answers the stored switch


def test_a_check_only_change_writes_one_version(store: _Claimed) -> None:
    before = store.documents[URI]
    written = store.log.count("row written")
    _metadata(check=False)
    after = store.documents[URI]
    assert store.log.count("row written") == written + 1
    assert after.version > before.version
    kept = ("content", "content_sha256", "title", "description", "tags", "revision")
    assert all(getattr(after, f) == getattr(before, f) for f in kept)
    again = _metadata(check=False)
    assert (again.outcome, again.updated, again.check) == ("unchanged", False, False)
    assert store.log.count("row written") == written + 1


def test_check_off_is_carried_by_upsert_mirror_and_sync(store: _Claimed) -> None:
    """A text write carries it from the row it replaces, as every route that writes text
    does (`documents.carry_sticky`: the repository mirror and a sync write through it)."""
    _metadata(check=False)
    asyncio.run(_upsert("second text"))
    assert store.documents[URI].check_off == 1
    assert "check_off" in documents.STICKY_COLUMNS
    prior = store.documents[URI]
    address = {
        "org": "o",
        "namespace": "n",
        "source_uri": URI,
        "version": prior.version + 1,
        "content": "synced text",
        "ingested_at": datetime(2026, 3, 1),
    }
    assert documents.build_document_row(prior=prior, **address)["check_off"] == 1
    assert documents.build_document_row(prior=None, **address)["check_off"] == 0
