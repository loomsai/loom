"""The screen of an internal rewrite of a stored document (`screening.owner_policy`,
`handle_knowledge_upsert(rewrite=True)`) and the held rows a later text of a document
keeps (`screening.held_rows`, `screening.retire_dropped`).

A defect these fail on: a speaker erasure that stores nothing under a refuse default and
leaves the words it removes, a rewrite that drops the source's allow patterns, a reindex
that masks or refuses what its source's allow patterns kept in its text and title, a
held row of an erased speaker's value left with its sealed copy and preview, and a kept
row whose preview still holds the erased words.

The credential-shaped values are joined from parts while a test runs.
"""

from __future__ import annotations

import re
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import SecretRefusedError
from server.erasure.domain import scopes
from server.erasure.domain import speaker_match as sm
from server.knowledge.api.models_knowledge import (
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertOutput,
)
from server.knowledge.app import screening, speaker_documents, writes
from server.knowledge.domain import screen
from server.knowledge.store import held_items
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store import sources as sources_store
from server.settings import settings
from tests.unit import speaker_world as sw
from tests.unit.speaker_world import NS, ORG

CLOUD = "AKIA" + "Q7" * 8
OTHER = "AKIA" + "Z3" * 8
KEY = b"k" * 32
URI = "zoom://acme/meetings/planning"
ALLOWED = re.escape(CLOUD)


def _held(value: str) -> str:
    ref = screen.ref(screen.span_key(KEY, value), screen.document_key(ORG, NS, URI))
    return f"[secret held: cloud_key {ref}]"


def _controls_row(policy: str, patterns: list[str], source_id: str = "s-zoom") -> dict[str, Any]:
    return {
        "source_name": "zoom",
        "source_id": source_id,
        "retention_days": 0,
        "retention_scope": "",
        "follow_store": 0,
        "recording_links": 0,
        "optout_reaction": "",
        "version": 1,
        "secret_policy": policy,
        "secret_allow_patterns": patterns,
    }


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The gate open, the hold key stubbed, the source `zoom` of the namespace with the
    controls `stores["row"]` (None: no row), and the held rows as a list."""
    state: dict[str, Any] = {
        "row": _controls_row("refuse", [ALLOWED]),
        "held": [],
        "source_reads": 0,
    }

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        return KEY

    async def decisions(*_: Any, **__: Any) -> dict[str, Any]:
        return {}

    async def get_source(org: str, ns: str, name: str, **_: Any) -> Any:
        state["source_reads"] += 1
        if name != "zoom":
            return None
        return SimpleNamespace(org=org, namespace=ns, name=name, kind="zoom", source_id="s-zoom")

    async def read_controls(org: str, ns: str, names: list[str], **_: Any) -> dict[str, Any]:
        return {"zoom": state["row"]} if state["row"] is not None else {}

    async def held_by_ref(org: str, ns: str, uri: str, refs: Any, **_: Any) -> list[Any]:
        return [
            dict(r)
            for r in state["held"]
            if r["source_uri"] == uri and r["state"] == "held" and r["placeholder_ref"] in refs
        ]

    async def retire_absent(org: str, ns: str, kept: Any, **_: Any) -> None:
        state["held"] = [
            r
            for r in state["held"]
            if r["source_uri"] not in kept
            or r["state"] != "held"
            or r["placeholder_ref"] in kept[r["source_uri"]]
        ]

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(settings, "knowledge_secret_policy_default", "refuse")
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "decisions_for", decisions)
    monkeypatch.setattr(held_items, "held_by_ref", held_by_ref)
    monkeypatch.setattr(held_items, "retire_absent", retire_absent)
    monkeypatch.setattr(sources_store, "get_source", get_source)
    monkeypatch.setattr(controls_store, "read_controls", read_controls)
    return state


async def test_a_rewrite_takes_its_sources_policy_and_patterns_and_masks_where_it_refuses(
    stores: dict[str, Any],
) -> None:
    pol = await screening.owner_policy(ORG, NS, ["source:zoom", "kind:meeting"])
    assert (pol.policy, pol.source_name) == ("redact", "zoom")
    assert pol.allow[0].fullmatch(CLOUD)
    # a run over the source's other documents reads its source and controls no more
    assert await screening.owner_policy(ORG, NS, ["source:zoom"]) is pol
    assert stores["source_reads"] == 1
    stores["row"] = _controls_row("hold", [])
    screening._owner_policies.clear()
    assert (await screening.owner_policy(ORG, NS, ["source:zoom"])).policy == "hold"
    # no source, or controls that do not decode: the default, where refuse masks too
    assert (await screening.owner_policy(ORG, NS, [])).policy == "redact"
    stores["row"] = _controls_row("bogus", [ALLOWED])
    screening._owner_policies.clear()
    pol = await screening.owner_policy(ORG, NS, ["source:zoom"])
    assert (pol.policy, pol.allow, pol.source_name) == ("redact", (), "zoom")


class _Stop(Exception):
    """Ends the write once its screened body reaches `prepare_text`."""


async def test_a_speaker_erasure_under_a_refuse_default_masks_a_value_and_stores(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    bodies: list[Any] = []

    async def same(body: Any, stamp: Any) -> Any:
        return body

    async def no_links(*_: Any, **__: Any) -> None:
        return None

    async def prepare(body: Any, **_: Any) -> Any:
        bodies.append(body)
        raise _Stop

    monkeypatch.setattr(writes, "_building_on_draft", same)
    monkeypatch.setattr(writes.link_targets, "resolve", no_links)
    monkeypatch.setattr(writes, "prepare_text", prepare)
    # A direct write of the same text under the same default is refused.
    with pytest.raises(SecretRefusedError):
        await screening.screen_text(
            org=ORG, namespace=NS, source_uri=URI, content=OTHER, title="", description=""
        )
    d = sw.meeting(URI, [("Ana Ruiz", sw.SHIP), ("Ben Ode", f"{sw.DEMO} with {OTHER} and {CLOUD}")])
    ana = sm.HashedPerson.of_scope(ORG, scopes.parse_speaker_scope(sw.stored(sw.request())))
    m = sm.match_turn_map(ana, d.turn_map, d.text, selected=None)
    with pytest.raises(_Stop):
        await speaker_documents.rewrite_document(
            ORG, NS, d, m, None, erasure_id=sw.ERASURE_ID, actor="human:ada"
        )
    (body,) = bodies
    assert sw.SHIP not in body.content and OTHER not in body.content
    assert screen.mask("cloud_key") in body.content
    assert CLOUD in body.content  # the source's allow pattern keeps it


async def test_a_reindex_keeps_what_its_sources_allow_patterns_keep_in_its_text_and_title(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A reindex of a synced document screens its stored text and its new title under its
    source's policy and allow patterns, as the sync that stored them did: an allowed value
    stays in both, and a refuse policy masks another rather than refuse the edit that
    already committed."""
    bodies: list[Any] = []

    async def same(body: Any, stamp: Any) -> Any:
        return body

    async def no_links(*_: Any, **__: Any) -> None:
        return None

    async def prepare(body: Any, **_: Any) -> Any:
        bodies.append(body)
        raise _Stop

    monkeypatch.setattr(writes, "_building_on_draft", same)
    monkeypatch.setattr(writes.link_targets, "resolve", no_links)
    monkeypatch.setattr(writes, "prepare_text", prepare)
    d = sw.meeting(URI, [("Ana Ruiz", f"rotate {CLOUD} weekly"), ("Ben Ode", sw.DEMO)])
    edit = KnowledgeUpdateMetadataInput(
        org=ORG, namespace=NS, source_uri=URI, title=f"Keys {CLOUD}", reindex=True
    )
    heads = await writes._masked_heads(edit, d.row)
    edited, _ = writes._edits(edit, d.row, heads)
    assert edited["title"] == f"Keys {CLOUD}"
    with pytest.raises(_Stop):
        await writes._reindex(edit, writes._Edit(d.row, edited, True, d.row.version))
    (body,) = bodies
    assert body.content == d.text and body.title == f"Keys {CLOUD}"
    # a value the patterns do not keep is masked under the refuse default, not refused
    bodies.clear()
    other = sw.meeting(URI, [("Ana Ruiz", f"{CLOUD} and {OTHER}")])
    with pytest.raises(_Stop):
        await writes._reindex(edit, writes._Edit(other.row, edited, True, other.row.version))
    (body,) = bodies
    assert CLOUD in body.content and OTHER not in body.content
    assert screen.mask("cloud_key") in body.content


async def test_erasing_one_of_two_speakers_retires_its_held_value_and_cuts_the_others_preview(
    stores: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    hold = screening.ScreenPolicy("hold", source_name="zoom")
    raw = sw.meeting(URI, [("Ana Ruiz", f"{sw.SHIP} {CLOUD}"), ("Ben Ode", f"{sw.DEMO} {OTHER}")])
    first = await screening.screen_text(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        content=raw.text,
        title="",
        description="",
        policy=hold,
    )
    args = {"org": ORG, "namespace": NS, "source_uri": URI, "chunk_of": lambda _: 0}
    author = {"agent": "-", "user_id": "-", "session_id": "-", "source_class": "imported"}
    rows = await screening.held_rows(
        first, revision=2, author=author, actor="sync", at=_at(), **args
    )
    stores["held"] = rows
    assert len(rows) == 2 and any(sw.SHIP in r["preview"] for r in rows)
    # The stored head holds both placeholders; Ana's turn is erased from it.
    d = sw.meeting(
        URI, [("Ana Ruiz", f"{sw.SHIP} {_held(CLOUD)}"), ("Ben Ode", f"{sw.DEMO} {_held(OTHER)}")]
    )
    assert d.text == first.content
    bodies: list[Any] = []

    async def upsert(body: Any, **_: Any) -> Any:
        bodies.append(body)
        return KnowledgeUpsertOutput(
            doc_id="d",
            chunks_created=1,
            chunks_superseded=1,
            embedding_model="m",
            embedding_dim=4,
            outcome="published",
            revision=3,
            written=True,
        )

    async def emit_many(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(speaker_documents.writes, "handle_knowledge_upsert", upsert)
    monkeypatch.setattr(speaker_documents.audit, "emit_many", emit_many)
    ana = sm.HashedPerson.of_scope(ORG, scopes.parse_speaker_scope(sw.stored(sw.request())))
    m = sm.match_turn_map(ana, d.turn_map, d.text, selected=None)
    await speaker_documents.rewrite_document(
        ORG, NS, d, m, None, erasure_id=sw.ERASURE_ID, actor="human:ada"
    )
    (body,) = bodies
    second = await screening.screen_text(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        content=body.content,
        title="",
        description="",
        policy=hold,
    )
    assert second.held == () and _held(OTHER) in second.content
    kept = await screening.held_rows(
        second, revision=3, author=author, actor="sync", at=_at(), **args
    )
    stores["held"] = [r for r in stores["held"] if r["match_hmac"] != kept[0]["match_hmac"]] + kept
    await screening.retire_dropped(ORG, NS, {URI: (second, d.row)})
    (left,) = stores["held"]
    assert left["match_hmac"] == screen.span_key(KEY, OTHER) and left["revision"] == 3
    assert sw.SHIP not in left["preview"] and left["char_starts"] == [
        second.content.index(_held(OTHER))
    ]


def _at() -> datetime:
    return datetime(2026, 1, 2)
