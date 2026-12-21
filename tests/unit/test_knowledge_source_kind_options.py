"""A shared native source's `kind_options`: the fleet gate an add or update that sends one
waits behind, the round trip through the registry row and the answers, and the sources
that take none.

A defect these fail on: an option written while an older build may still rewrite the row
and drop it, a gate read for a call that sends no option, an option stored on a source
that takes none, a later build's option lost on this build's rewrite, and an answer that
says a source tags authors it does not.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest

from server.auth import machines
from server.core.errors import LoomServerError
from server.knowledge.api.models_sources import (
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_gates
from server.knowledge.app import sources as app
from server.knowledge.domain import kinds
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import (
    BACKFILL_GATED_ABOVE,
    KIND_OPTIONS_MIGRATION,
    SLACK_BACKFILL_MIGRATION,
    SLACK_SOURCE_MIGRATION,
    KnowledgeSource,
)
from server.knowledge.store import sources as store
from tests.unit.test_knowledge_source_slack import _added as _slack_added
from tests.unit.test_knowledge_source_slack import _stored as _slack_stored
from tests.unit.test_knowledge_source_slack import _update as _slack_update
from tests.unit.test_knowledge_source_slack import _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_sources import FOLDER, NS, ORG, _add, _Store

ON = {"author_tags": True}
DRIVE_TYPES = sorted(kinds.SPECS["gdrive"].document_item_types)


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The fleet reads a call makes, and the migration every live process runs."""
    state: dict[str, Any] = {"at": KIND_OPTIONS_MIGRATION, "asked": []}

    async def _fleet_at(ch: Any, migration: int) -> bool:
        state["asked"].append(migration)
        return migration <= state["at"]

    monkeypatch.setattr(machines, "fleet_at", _fleet_at)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    return state


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _refusal(call: Any) -> dict[str, Any]:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(call)
    return e.value.to_detail()


def _stored(fake: _Store) -> KnowledgeSource:
    return fake.rows[(ORG, NS, "design-decks")]


def _added(fake: _Store) -> KnowledgeSource:
    asyncio.run(app.handle_knowledge_source_add(_add()))
    return _stored(fake)


def _listed() -> Any:
    out = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=ORG, namespace=NS))
    )
    [entry] = out.sources
    return entry


def _rollout(detail: dict[str, Any]) -> tuple[Any, ...]:
    return (detail["code"], detail["reason"], detail["retry_after_s"])


ROLLOUT = ("OVERLOADED", "rollout_incomplete", 30)


# ---- the gate ---------------------------------------------------------------------------


def test_the_gate_names_the_highest_migration_a_call_s_shapes_need() -> None:
    folder = [{"type": "folder", "id": FOLDER, "recursive": False}]
    recursive = [{"type": "folder", "id": FOLDER, "recursive": True}]
    assert source_gates.gate_of("gdrive", folder, {}, {}) == 0
    assert source_gates.gate_of("gdrive", recursive, {}, {}) == source_gates.ITEMS_MIGRATION
    assert source_gates.gate_of("recording", [], {}, {}) == 0
    assert source_gates.gate_of("slack", [], {}, {}) == SLACK_SOURCE_MIGRATION
    assert source_gates.gate_of("gdrive", folder, ON, {}) == KIND_OPTIONS_MIGRATION
    assert source_gates.gate_of("slack", [], ON, {}) == KIND_OPTIONS_MIGRATION
    # The config the call would store: a Slack window an older build cannot read.
    wide = {"backfill_days": BACKFILL_GATED_ABOVE + 1}
    assert source_gates.gate_of("slack", [], {}, wide) == SLACK_BACKFILL_MIGRATION
    known = {"backfill_days": BACKFILL_GATED_ABOVE}
    assert source_gates.gate_of("slack", [], {}, known) == SLACK_SOURCE_MIGRATION


def test_an_option_s_own_gate_fires_when_it_is_sent(monkeypatch: pytest.MonkeyPatch) -> None:
    later = KIND_OPTIONS_MIGRATION + 100
    drive = kinds.SPECS["gdrive"]
    gated = dataclasses.replace(
        drive, options=(dataclasses.replace(kinds.AUTHOR_TAGS, gate=later),)
    )
    monkeypatch.setattr(kinds, "SPECS", {**kinds.SPECS, "gdrive": gated})
    folder = [{"type": "folder", "id": FOLDER, "recursive": False}]
    assert source_gates.gate_of("gdrive", folder, ON, {}) == later
    assert source_gates.gate_of("gdrive", folder, {}, {}) == 0


def test_the_gate_migration_is_a_comment_only_file() -> None:
    from pathlib import Path

    migrations = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
    [found] = migrations.glob(f"{KIND_OPTIONS_MIGRATION:03d}_*.sql")
    lines = [ln for ln in found.read_text().splitlines() if ln.strip()]
    assert lines and all(ln.startswith("--") for ln in lines)


def test_an_add_with_an_option_waits_for_the_fleet_and_writes_nothing(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    fleet["at"] = KIND_OPTIONS_MIGRATION - 1
    detail = _refusal(app.handle_knowledge_source_add(_add(kind_options=ON)))
    assert _rollout(detail) == ROLLOUT
    assert fleet["asked"] == [KIND_OPTIONS_MIGRATION]
    assert fake.rows == {} and fake.probes == []


def test_an_add_or_update_without_an_option_reads_no_fleet(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    fleet["at"] = 0
    _added(fake)
    asyncio.run(app.handle_knowledge_source_update(_update(include=["pdf"])))
    assert fleet["asked"] == []


LATER = 10**9  # a migration no live process runs yet


def _gated_on(monkeypatch: pytest.MonkeyPatch, item_id: str) -> list[list[dict[str, Any]]]:
    """`gate_of` with a row keyed on the item `item_id`, which needs `LATER`, over a fleet
    that runs every migration below it; each call's items are returned."""
    seen: list[list[dict[str, Any]]] = []
    real = source_gates.gate_of

    def gate_of(kind: str, items: Any, kind_options: Any, config: Any) -> int:
        seen.append([dict(i) for i in items])
        if any(i.get("id") == item_id for i in items):
            return LATER
        return real(kind, items, kind_options, config)

    async def fleet_at(ch: Any, migration: int) -> bool:
        return migration < LATER

    monkeypatch.setattr(source_gates, "gate_of", gate_of)
    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    return seen


def test_a_drive_update_adding_an_item_a_later_gate_keys_on_waits_before_the_probe(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the update gates on the stored items alone: the added one opens no gate."""
    _added(fake)
    fake.probes.clear()
    before = dict(fake.rows)
    seen = _gated_on(monkeypatch, "1NeWfOlDeRiDxYz")
    folder = {"type": "folder", "id": "1NeWfOlDeRiDxYz", "recursive": False}
    detail = _refusal(app.handle_knowledge_source_update(_update(add_items=[folder])))
    assert _rollout(detail) == ROLLOUT
    assert folder in seen[-1]
    assert fake.probes == [] and fake.rows == before


def test_a_slack_update_adding_a_channel_a_later_gate_keys_on_waits_before_the_probe(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the Slack update gates on the stored channels alone: the added one opens
    no gate."""
    src = _slack_added(world)
    seen = _gated_on(monkeypatch, "C0123ABCE")
    link = "https://acme.slack.com/archives/C0123ABCE"
    body = _slack_update(add_links=[link], members_notified=True)
    detail = _refusal(app.handle_knowledge_source_update(body))
    assert _rollout(detail) == ROLLOUT
    assert "C0123ABCE" in [i["id"] for i in seen[-1]]
    assert _slack_stored(world) == src and world.slack.requests == []


def test_a_dry_run_with_an_option_reads_no_fleet_and_answers_it(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    fleet["at"] = 0
    out = asyncio.run(app.handle_knowledge_source_add(_add(kind_options=ON, dry_run=True)))
    assert fleet["asked"] == [] and fake.rows == {}
    assert out.kind_options is not None and out.kind_options.author_tags is True
    assert out.author_tag_types == DRIVE_TYPES


def test_an_option_only_update_waits_for_the_fleet_and_writes_nothing(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    _added(fake)
    fleet["at"] = KIND_OPTIONS_MIGRATION - 1
    before = dict(fake.rows)
    detail = _refusal(app.handle_knowledge_source_update(_update(kind_options=ON)))
    assert _rollout(detail) == ROLLOUT
    assert fleet["asked"] == [KIND_OPTIONS_MIGRATION]
    assert fake.rows == before


def test_an_option_only_slack_update_waits_for_the_fleet_and_writes_nothing(
    world: _World,
) -> None:
    src = _slack_added(world)
    world.fleet["ready"] = False
    world.fleet["asked"].clear()
    detail = _refusal(app.handle_knowledge_source_update(_slack_update(kind_options=ON)))
    assert _rollout(detail) == ROLLOUT
    assert world.fleet["asked"] == [KIND_OPTIONS_MIGRATION]
    assert _slack_stored(world) == src and world.slack.requests == []


# ---- the round trip ---------------------------------------------------------------------


def test_a_source_answers_its_options_unset_and_no_author_types(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    _added(fake)
    entry = _listed()
    assert entry.kind_options is not None and entry.kind_options.author_tags is None
    assert entry.author_tag_types == []
    body = KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
    inspected = asyncio.run(app.handle_knowledge_source_inspect(body))
    assert inspected.kind_options == entry.kind_options and inspected.author_tag_types == []


def test_an_option_only_update_stores_and_answers_the_option(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    src = _added(fake)
    out = asyncio.run(app.handle_knowledge_source_update(_update(kind_options=ON)))
    assert out.kind_options is not None and out.kind_options.author_tags is True
    assert out.author_tag_types == DRIVE_TYPES
    stored = _stored(fake)
    assert stored.kind_options == ON
    assert (stored.source_id, stored.items, stored.config) == (src.source_id, src.items, src.config)
    assert _listed().author_tag_types == DRIVE_TYPES


def test_the_audit_rows_name_the_options_a_call_set(fake: _Store, fleet: dict[str, Any]) -> None:
    """Fails when an add or an option-only update leaves an audit row that does not say
    which options it set."""
    body = _add(kind_options=ON)
    out = asyncio.run(app.handle_knowledge_source_add(body))
    assert app.source_add_audit_subject(body, out.model_dump())["kind_options"] == ON
    off = _update(kind_options={"author_tags": False})
    out = asyncio.run(app.handle_knowledge_source_update(off))
    assert app.source_update_audit_subject(off, out.model_dump())["kind_options"] == {
        "author_tags": False
    }
    # A call that sets none, or sends one null, names none.
    kept = _update(kind_options={"author_tags": None})
    out = asyncio.run(app.handle_knowledge_source_update(kept))
    assert "kind_options" not in app.source_update_audit_subject(kept, out.model_dump())


def test_an_option_sent_again_answers_without_a_write(fake: _Store, fleet: dict[str, Any]) -> None:
    _added(fake)
    asyncio.run(app.handle_knowledge_source_update(_update(kind_options=ON)))
    written = []

    async def _insert(src: KnowledgeSource) -> None:
        written.append(src)

    fake.insert_source = _insert  # type: ignore[method-assign]
    out = asyncio.run(app.handle_knowledge_source_update(_update(kind_options=ON)))
    assert written == [] and out.author_tag_types == DRIVE_TYPES


def test_null_keeps_the_option_and_false_stores_it(fake: _Store, fleet: dict[str, Any]) -> None:
    _added(fake)
    asyncio.run(app.handle_knowledge_source_update(_update(kind_options=ON)))
    out = asyncio.run(
        app.handle_knowledge_source_update(_update(kind_options={"author_tags": None}))
    )
    assert _stored(fake).kind_options == ON and out.author_tag_types == DRIVE_TYPES
    out = asyncio.run(
        app.handle_knowledge_source_update(_update(kind_options={"author_tags": False}))
    )
    assert _stored(fake).kind_options == {"author_tags": False}
    assert out.kind_options is not None and out.kind_options.author_tags is False
    assert out.author_tag_types == []


def test_an_add_stores_its_options(fake: _Store, fleet: dict[str, Any]) -> None:
    out = asyncio.run(app.handle_knowledge_source_add(_add(kind_options=ON)))
    assert _stored(fake).kind_options == ON
    assert out.kind_options is not None and out.kind_options.author_tags is True
    assert fleet["asked"] == [KIND_OPTIONS_MIGRATION]


def test_an_option_only_slack_update_stores_and_answers_the_option(world: _World) -> None:
    _slack_added(world)
    out = asyncio.run(app.handle_knowledge_source_update(_slack_update(kind_options=ON)))
    assert _slack_stored(world).kind_options == ON and world.slack.requests == []
    assert out.kind_options is not None and out.kind_options.author_tags is True
    assert out.author_tag_types == sorted(kinds.SPECS["slack"].document_item_types)


def test_the_row_holds_the_options_and_keeps_a_key_this_build_does_not_know() -> None:
    src = KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="design-decks",
        kind="gdrive",
        source_id="s1",
        items=[{"type": "folder", "id": FOLDER, "recursive": False}],
        kind_options={**ON, "later_option": "kept"},
    )
    columns = store._raw_columns(src)
    assert json.loads(columns["options_json"]) == {"kind_options": {**ON, "later_option": "kept"}}
    row = {"org": ORG, "namespace": NS, "name": "design-decks", "source_id": "s1", **columns}
    back = store._source(row)
    assert back.kind_options == {**ON, "later_option": "kept"}
    # The answer names only declared options, each unset one at its default.
    assert kinds.entry_options(back) == {**ON, "include_comments": False}
    plain = dataclasses.replace(src, kind_options={})
    assert json.loads(store._raw_columns(plain)["options_json"]) == {}


def test_an_update_keeps_a_stored_key_this_build_does_not_know(
    fake: _Store, fleet: dict[str, Any]
) -> None:
    src = _added(fake)
    fake.rows[(ORG, NS, src.name)] = dataclasses.replace(src, kind_options={"later_option": 1})
    asyncio.run(app.handle_knowledge_source_update(_update(kind_options=ON)))
    assert _stored(fake).kind_options == {"later_option": 1, **ON}


# ---- sources that take none -------------------------------------------------------------


@pytest.mark.parametrize("mode", ["crawl", "connected"])
def test_an_add_of_a_source_that_takes_no_options_is_refused_before_dispatch(
    fake: _Store, fleet: dict[str, Any], monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    from server.knowledge.app import connected_sources, crawl_sources

    async def _dispatched(*args: Any, **kw: Any) -> None:
        raise AssertionError("dispatched")

    monkeypatch.setattr(crawl_sources, "add", _dispatched)
    monkeypatch.setattr(connected_sources, "add", _dispatched)
    detail = _refusal(
        app.handle_knowledge_source_add(_add(credential_mode=mode, credential="", kind_options=ON))
    )
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "kind_options")
    assert fake.rows == {} and fleet["asked"] == []


@pytest.mark.parametrize(
    "change",
    [
        {"credential_mode": "crawl"},
        {"credential_mode": "connected", "owner_subject": "person"},
        {"worker_history": domain.WorkerSourceHistory("mcp", "gdrive", "{}", "[]", "{}")},
    ],
    ids=["crawl", "connected", "worker"],
)
@pytest.mark.parametrize("paused", [None, True])
def test_an_update_of_a_source_that_takes_no_options_is_refused_before_dispatch(
    fake: _Store,
    fleet: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    change: dict[str, Any],
    paused: bool | None,
) -> None:
    from server.knowledge.app import connected_sources, crawl_sources

    async def _dispatched(*args: Any, **kw: Any) -> None:
        raise AssertionError("dispatched")

    monkeypatch.setattr(crawl_sources, "update", _dispatched)
    monkeypatch.setattr(connected_sources, "update", _dispatched)
    monkeypatch.setattr(app, "_set_paused", _dispatched)
    src = _added(fake)
    fake.rows[(ORG, NS, src.name)] = dataclasses.replace(src, **change)
    before = dict(fake.rows)
    detail = _refusal(app.handle_knowledge_source_update(_update(kind_options=ON, paused=paused)))
    assert (detail["code"], detail["reason"]) == ("BAD_CONFIG", "kind_options")
    assert fake.rows == before and fleet["asked"] == []
