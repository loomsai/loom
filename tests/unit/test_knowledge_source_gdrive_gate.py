"""The fleet gate of a Drive source's added file kinds (spreadsheets, `.xlsx`, Markdown,
text, CSV and HTML) and of its comments option: every add and update path that would
store one waits until every live process reads it, and a default `include` waits for
nothing.

A defect these fail on: a path that stores a kind an older build's listing cannot name
(its turn would fail on the source), the gate read from the stored config alone so a
sent `include` or filter opens none, and a gate read for a call that names no new kind.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.auth import machines
from server.core import request_work
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import KnowledgeSourceAddInput, KnowledgeSourceUpdateInput
from server.knowledge.app import crawl_sources, source_gates
from server.knowledge.app import sources as app
from server.knowledge.domain.sources import (
    GDRIVE_FORMATS,
    GDRIVE_FORMATS_MIGRATION,
    KIND_OPTIONS_MIGRATION,
    KnowledgeSource,
)
from tests.unit.test_knowledge_sources import FOLDER, NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture

ROLLOUT = ("OVERLOADED", "rollout_incomplete", 30)
SHEETS = {"include": ["sheets"]}


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The fleet reads a call makes; every live process runs `at` and the ones below it."""
    state: dict[str, Any] = {"at": GDRIVE_FORMATS_MIGRATION - 1, "asked": []}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return migration <= state["at"]

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def _refused(call: Any) -> tuple[Any, ...]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    detail = e.value.to_detail()
    return (detail["code"], detail["reason"], detail["retry_after_s"])


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _added(fake: _Store) -> KnowledgeSource:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    return fake.rows[(ORG, NS, "design-decks")]


def test_the_gate_reads_include_and_a_filter_s_kinds() -> None:
    folder = [{"type": "folder", "id": FOLDER, "recursive": False}]
    plain = [{"type": "filter", "kinds": ["pdf"]}]
    assert source_gates.gate_of("gdrive", folder, {}, {"include": ["docs", "docx"]}) == 0
    for kind in sorted(GDRIVE_FORMATS):
        assert source_gates.gate_of("gdrive", folder, {}, {"include": ["docs", kind]}) == (
            GDRIVE_FORMATS_MIGRATION
        )
        csv = [{"type": "filter", "kinds": [kind]}]
        assert source_gates.gate_of("gdrive", csv, {}, {}) >= GDRIVE_FORMATS_MIGRATION
    assert source_gates.gate_of("gdrive", plain, {}, {}) < GDRIVE_FORMATS_MIGRATION
    sent = {"include_comments": True}
    assert source_gates.gate_of("gdrive", folder, sent, {}) == GDRIVE_FORMATS_MIGRATION


def test_the_gate_migration_is_a_comment_only_file() -> None:
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [found] = migrations.glob(f"{GDRIVE_FORMATS_MIGRATION:03d}_*.sql")
    assert found.name == f"{GDRIVE_FORMATS_MIGRATION}_gdrive_formats_gate.sql"
    lines = [ln for ln in found.read_text().splitlines() if ln.strip()]
    assert lines and all(ln.startswith("--") for ln in lines)
    assert GDRIVE_FORMATS_MIGRATION > KIND_OPTIONS_MIGRATION


@pytest.mark.parametrize(
    "body",
    [
        {"config": {"folder_ids": [FOLDER], **SHEETS}},
        {"config": None, "items": [{"type": "folder", "id": FOLDER}], **SHEETS},
        {"config": None, "items": [{"type": "filter", "kinds": ["csv"]}], "include": ["csv"]},
        {"kind_options": {"include_comments": True}},
    ],
    ids=["config-include", "include", "filter-kinds", "include-comments"],
)
def test_an_add_naming_a_new_kind_or_comments_waits_for_the_fleet(
    fake: _Store, fleet: dict[str, Any], body: dict[str, Any]
) -> None:
    assert _refused(app.handle_knowledge_source_add(_add(**body))) == ROLLOUT
    assert fake.rows == {} and fake.probes == []
    assert GDRIVE_FORMATS_MIGRATION in fleet["asked"]
    fleet["at"] = GDRIVE_FORMATS_MIGRATION
    asyncio.run(app.handle_knowledge_source_add(_add(**body)))
    assert (ORG, NS, "design-decks") in fake.rows


def test_an_add_with_the_default_include_reads_no_fleet(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    fleet["at"] = 0
    asyncio.run(app.handle_knowledge_source_add(_add()))
    stored = fake.rows[(ORG, NS, "design-decks")]
    assert stored.config["include"] == ["docs", "slides", "pdf", "pptx"]
    assert fleet["asked"] == []


@pytest.mark.parametrize(
    "body",
    [
        {"include": ["docs", "sheets"]},
        {"add_items": [{"type": "filter", "kinds": ["docs", "csv"]}]},
        {"kind_options": {"include_comments": True}},
    ],
    ids=["include", "filter-kinds", "include-comments"],
)
def test_a_shared_update_naming_a_new_kind_or_comments_waits_for_the_fleet(
    fake: _Store, fleet: dict[str, Any], body: dict[str, Any]
) -> None:
    src = _added(fake)
    fake.probes.clear()
    assert _refused(app.handle_knowledge_source_update(_update(**body))) == ROLLOUT
    assert fake.rows[(ORG, NS, "design-decks")] == src and fake.probes == []
    fleet["at"] = GDRIVE_FORMATS_MIGRATION
    asyncio.run(app.handle_knowledge_source_update(_update(**body)))
    assert fake.rows[(ORG, NS, "design-decks")] != src


def test_an_update_to_older_kinds_reads_no_new_gate(fake: _Store, fleet: dict[str, Any]) -> None:
    _added(fake)
    fleet["asked"].clear()
    asyncio.run(app.handle_knowledge_source_update(_update(include=["docs", "docx"])))
    assert fake.rows[(ORG, NS, "design-decks")].config["include"] == ["docs", "docx"]
    assert fleet["asked"] == []


_CRAWLED = KnowledgeSource(
    org=ORG,
    namespace=NS,
    name="workspace",
    kind="gdrive",
    source_id="a8895a80-d41c-4515-8c89-57fc1f7b4994",
    config={"include": ["docs"]},
    credential_mode="crawl",
    access="mirrored",
    items=[{"type": "folder", "id": FOLDER}],
)


class _Approved(Exception):
    """The crawl path passed the gate and went on to approve the change."""


@pytest.fixture
def crawl(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[KnowledgeSource]]:
    """A crawl source's update and add up to the approval, which records the source it
    was asked to approve and stops."""
    approved: list[KnowledgeSource] = []

    async def _nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def _approve(source: KnowledgeSource, *_a: Any, **_k: Any) -> Any:
        approved.append(source)
        raise _Approved

    monkeypatch.setattr(crawl_sources, "_draft", _nothing)
    monkeypatch.setattr(crawl_sources.crawl_authority, "validate_indexed", _nothing)
    monkeypatch.setattr(crawl_sources.crawl_authority, "open_credential", lambda s: "key")
    monkeypatch.setattr(crawl_sources, "_approve", _approve)
    marker = request_work._current.set(None)
    request_work.begin()
    yield approved
    request_work._current.reset(marker)


def test_a_crawl_update_naming_a_new_kind_waits_for_the_fleet(
    fleet: dict[str, Any], crawl: list[KnowledgeSource]
) -> None:
    body = _update(include=["docs", "sheets"])
    assert _refused(crawl_sources.update(_CRAWLED, body)) == ROLLOUT
    assert crawl == []
    fleet["at"] = GDRIVE_FORMATS_MIGRATION
    with pytest.raises(_Approved):
        asyncio.run(crawl_sources.update(_CRAWLED, body))
    assert crawl[0].config["include"] == ["docs", "sheets"]


def test_a_crawl_add_naming_a_new_kind_waits_for_the_fleet(
    fleet: dict[str, Any], crawl: list[KnowledgeSource]
) -> None:
    body = KnowledgeSourceAddInput(
        org=ORG,
        namespace=NS,
        name="workspace",
        kind="gdrive",
        credential_mode="crawl",
        credential="key",
        items=[{"type": "folder", "id": FOLDER}],
        include=["md"],
        crawl_options={
            "directory_subject": "directory@example.com",
            "subjects": [{"type": "group", "email": "team@example.com"}],
        },
    )
    named = {"name": "workspace", "kind": "gdrive", "config": {"include": ["md"]}}
    call = crawl_sources.add(body, items=list(_CRAWLED.items), **named)
    assert _refused(call) == ROLLOUT and crawl == []
    # A dry run stores nothing, so it waits for no gate.
    dry = body.model_copy(update={"dry_run": True})
    with pytest.raises(_Approved):
        asyncio.run(crawl_sources.add(dry, items=list(_CRAWLED.items), **named))
    fleet["at"] = GDRIVE_FORMATS_MIGRATION
    with pytest.raises(_Approved):
        asyncio.run(crawl_sources.add(body, items=list(_CRAWLED.items), **named))
