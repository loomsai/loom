"""A namespace's `link_suggestions` switch on the registry row: `namespace.register` turns it
off only once every live replica runs the migration that adds the column and turns it on at
once, an unread switch reads off, the replica that served the change reads it again
at once, and `namespace.get` and `namespace.list` serve it."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError
from server.identity.api.models import NamespaceGetInput, NamespaceListInput
from server.identity.app import namespace as h
from server.identity.app.capture_switches import LINK_SUGGESTIONS
from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
from server.identity.store import namespaces as namespaces_repo
from server.knowledge.api.models_anchors import DocumentRulesOut
from server.memory.domain import link_suggestions as ls
from tests.unit.test_namespace_curator_mode import _Reads, _stored
from tests.unit.test_namespace_register_preserve import _existing
from tests.unit.test_namespace_user_corrections import _Fleet, _register, _row


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    from server.auth import machines

    seen = _Fleet()
    monkeypatch.setattr(machines, "fleet_at", seen.fleet_at)
    monkeypatch.setattr(h, "resolve_subject", lambda *_a, **_k: "o@x")
    return seen


@pytest.fixture(autouse=True)
def _no_cached_switch() -> Iterator[None]:
    LINK_SUGGESTIONS.cache.clear()
    yield
    LINK_SUGGESTIONS.cache.clear()


def test_none_keeps_the_stored_value() -> None:
    assert _row(None)["link_suggestions"] is None
    assert _row(_existing(link_suggestions=False))["link_suggestions"] is False
    assert _row(_existing(link_suggestions=False), link_suggestions=True)["link_suggestions"]


async def test_false_waits_for_the_fleet(monkeypatch: pytest.MonkeyPatch, fleet: _Fleet) -> None:
    stored = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], link_suggestions=None)
    with pytest.raises(OverloadedError, match="link_suggestions") as refused:
        await _register(monkeypatch, stored, link_suggestions=False)
    assert refused.value.extra == {"retry_after_s": 30} and fleet.asked == [ls.MIGRATION]
    fleet.ready = True
    [(_, [row])] = (await _register(monkeypatch, stored, link_suggestions=False)).inserts
    assert row["link_suggestions"] is False
    # A switch already off asks nothing of the fleet.
    fleet.asked.clear()
    fleet.ready = False
    off = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], link_suggestions=False)
    [(_, [kept])] = (await _register(monkeypatch, off, link_suggestions=False)).inserts
    assert kept["link_suggestions"] is False and fleet.asked == []


@pytest.mark.parametrize("stored", [None, False, True])
async def test_true_is_taken_at_once(
    monkeypatch: pytest.MonkeyPatch, fleet: _Fleet, stored: bool | None
) -> None:
    row = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], link_suggestions=stored)
    [(_, [written])] = (await _register(monkeypatch, row, link_suggestions=True)).inserts
    assert written["link_suggestions"] is True and fleet.asked == []


async def test_unread_switch_counts_off(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unread(org: str, namespace: str, column: str) -> bool | None:
        raise ConnectionError("no route to ClickHouse")

    monkeypatch.setattr(namespaces_repo, "switch", unread)
    assert await LINK_SUGGESTIONS.on("o", "n") is False
    # Not cached: the next capture reads it again.
    assert LINK_SUGGESTIONS.cache.get(("o", "n")) is None


async def test_forget_drops_the_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    stored: list[bool | None] = [None]
    reads: list[str] = []

    async def read(org: str, namespace: str, column: str) -> bool | None:
        reads.append(column)
        return stored[0]

    monkeypatch.setattr(namespaces_repo, "switch", read)
    assert await LINK_SUGGESTIONS.on("o", "n") is True
    stored[0] = False
    assert await LINK_SUGGESTIONS.on("o", "n") is True and reads == ["link_suggestions"]
    # The register's cache drop reaches every switch of the namespace.
    h._forget_cached_settings("o", "n")
    assert await LINK_SUGGESTIONS.on("o", "n") is False and len(reads) == 2


async def test_a_read_under_way_across_a_forget_is_not_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored: list[bool | None] = [None]
    sequential: list[bool] = []  # per read: whether it read with sequential consistency

    async def read(org: str, namespace: str, column: str) -> bool | None:
        seen = stored[0]
        if not sequential:  # a register lands after the first read saw the row
            stored[0] = False
            h._forget_cached_settings("o", "n")
        sequential.append(sequential_reads_active())
        return seen

    monkeypatch.setattr(namespaces_repo, "switch", read)
    assert await LINK_SUGGESTIONS.on("o", "n") is True
    # The next capture reads the switch the register wrote, not the value read before it,
    # and from a replica its insert has reached.
    assert await LINK_SUGGESTIONS.on("o", "n") is False and sequential == [True, True]


async def test_get_and_list_answer_the_switch(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _no_types(org: str, namespace: str) -> list[dict[str, Any]]:
        return []

    async def _no_guide(org: str, namespaces: list[str]) -> dict[str, Any]:
        return {}

    async def _every_collection(org: str) -> None:
        return None

    async def _no_rules(org: str, namespace: str) -> DocumentRulesOut:
        return DocumentRulesOut(namespace=namespace)

    monkeypatch.setattr("server.memory.app.namespace_types.list_type_configs", _no_types)
    monkeypatch.setattr(h.document_rules, "served_of", _no_rules)
    monkeypatch.setattr(h.namespace_guides, "summaries", _no_guide)
    monkeypatch.setattr("server.auth.context.readable_collections", _every_collection)
    for stored, served in ((None, None), (0, False), (1, True)):
        reads = _Reads(_stored(link_suggestions=stored))
        monkeypatch.setattr(h, "get_client", lambda reads=reads: reads)
        got = await h.handle_namespace_get(NamespaceGetInput(org="o", namespace="n"))
        listed = await h.handle_namespace_list(NamespaceListInput(org="o"))
        assert got.link_suggestions is served and listed.rows[0].link_suggestions is served
        assert all("link_suggestions" in sql for sql in reads.statements)
