"""The write path's screening (`server/knowledge/app/screening.py`) and what reads it:
the policy that applies, the rollout gate, a detector failure, a refusal and what a sync
turn counts, what a write's body keeps, the held chunk rows, the hidden-text rules for a
held placeholder, what follows a stored write (its values counted once, the held rows its
text dropped retired, on a pending bulk write too, and a retirement that fails), a
source's secret settings on a source of any kind and their bounds, and the readers that
answer them.

The credential-shaped values are joined from parts while a test runs.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.core.errors import LoomServerError, OverloadedError, SecretRefusedError
from server.core.pg_lease import PublicationPending
from server.insights.app import provider_rebuild_batch
from server.knowledge.api.models_knowledge import KnowledgeBulkAddInput, KnowledgeUpsertInput
from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import document_effects, screening, writes
from server.knowledge.app import sources as app
from server.knowledge.domain import hidden_text, screen
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.hidden_text import HiddenMarks, HiddenSpan
from server.knowledge.domain.source_controls import Controls, StoredControls
from server.knowledge.store import chunks as chunk_store
from server.knowledge.store import held_items
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from server.settings import settings
from tests.unit.embedder_tokens import set_windows
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_assigned_source import _row as _worker_source
from tests.unit.test_crawl_source_handlers import _SOURCE as _CRAWL_SOURCE
from tests.unit.test_knowledge_sources import NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_knowledge_writes import _Store as _Documents

CLOUD = "AKIA" + "Q7" * 8
SIG = "Qm9Lp2Xr8Tz4Vw6Yb3Nc5Df7"  # a link signature's shape
KEY = b"k" * 32


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """The gate open, the hold key and the decisions stubbed, each read counted."""
    seen = {"key": 0, "decisions": 0}

    async def opened() -> bool:
        return True

    async def key() -> bytes:
        seen["key"] += 1
        return KEY

    async def decisions(*_: Any, **__: Any) -> dict[str, str]:
        seen["decisions"] += 1
        return {}

    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    monkeypatch.setattr(screening, "screen_open", opened)
    monkeypatch.setattr(screening, "hold_key", key)
    monkeypatch.setattr(held_items, "decisions_for", decisions)
    return seen


def _screen(content: str, **kw: Any) -> screening.Screened:
    args = {"org": ORG, "namespace": NS, "source_uri": "docs/a.md", "title": "", "description": ""}
    return asyncio.run(screening.screen_text(content=content, **(args | kw)))


def test_a_text_with_nothing_found_reads_neither_the_key_nor_the_decisions(
    reads: dict[str, int],
) -> None:
    s = _screen("plain words <!-- a note -->")
    assert reads == {"key": 0, "decisions": 0}
    assert s.content == "plain words <!-- a note -->" and not s.drop_original
    assert [x.reason for x in s.spans] == ["markup_comment"]


def test_the_deployment_default_masks_and_the_body_sends_no_original(
    reads: dict[str, int],
) -> None:
    s = _screen(f"key {CLOUD}", title=f"t {CLOUD}", description=CLOUD)
    assert s.content == "key [secret removed: cloud_key]" and s.masked == 1
    assert s.title == "t [secret removed: cloud_key]"
    assert s.description == "[secret removed: cloud_key]"
    assert s.drop_original and reads == {"key": 1, "decisions": 1}


def _held(value: str, kind: str = "cloud_key", uri: str = "docs/a.md") -> str:
    ref = screen.ref(screen.span_key(KEY, value), screen.document_key(ORG, NS, uri))
    return f"[secret held: {kind} {ref}]"


def test_a_held_value_is_sealed_and_its_placeholder_names_its_row(
    reads: dict[str, int],
) -> None:
    pol = screening.ScreenPolicy("hold", source_name="wiki")
    s = _screen(f"x {CLOUD} y", policy=pol)
    assert s.content == f"x {_held(CLOUD)} y"
    assert [h.kind for h in s.held] == ["cloud_key"] and len(s.sealed) == 1
    assert s.sealed[0] != CLOUD and s.source_name == "wiki"
    # a text that already holds the placeholder (a rechunk's) holds no value of its own
    again = _screen(s.content, policy=pol)
    assert again.content == s.content and again.held == ()
    assert [x.reason for x in again.spans] == [hidden_text.HELD]


def test_a_refusal_raises_with_the_kinds_and_a_sync_turn_counts_it(
    reads: dict[str, int],
) -> None:
    pol = screening.ScreenPolicy("refuse")
    with screening.sync_turn(pol) as counts:
        assert screening.turn_policy() is pol
        with pytest.raises(SecretRefusedError) as e:
            _screen(f"{CLOUD}", policy=pol)
        s = _screen(f"{CLOUD}", policy=screening.ScreenPolicy("redact"))
        assert (counts.refused, counts.masked) == (1, 0)  # screened, not yet stored
        asyncio.run(screening.after_stored(ORG, NS, {"docs/a.md": (s, None)}))
    assert screening.turn_policy() is None
    assert e.value.extra["kinds"] == ["cloud_key"] and e.value.status_code == 422
    assert (counts.refused, counts.masked, counts.held) == (1, 1, 0)


def test_before_the_gate_hold_masks_and_a_detector_failure_refuses(
    reads: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(screening, "screen_open", closed)
    s = _screen(f"{CLOUD} <!-- c -->", policy=screening.ScreenPolicy("hold"))
    assert s.content == "[secret removed: cloud_key] <!-- c -->" and s.spans == ()

    def broken(_: str) -> Any:
        raise RuntimeError("detector")

    monkeypatch.setattr(screen.sensitivity, "high_kind_spans", broken)
    with pytest.raises(OverloadedError) as e:
        _screen("anything")
    # retried: once every replica reads a held span, the retry holds the text
    assert e.value.extra["reason"] == "screen_failed" and e.value.status_code == 503
    assert e.value.extra["retry_after_s"] == 30


def test_after_the_gate_a_detector_failure_holds_the_whole_text(
    reads: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(_: str) -> Any:
        raise RuntimeError("detector")

    monkeypatch.setattr(screen.sensitivity, "high_kind_spans", broken)
    s = _screen("a secret the detector could not read", title="a title")
    assert s.content == _held("a secret the detector could not read", "detector_error")
    assert len(s.held) == 1
    assert s.title == "[secret removed: detector_error]"


def test_the_settings_write_waits_for_every_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    async def behind(*_: Any) -> bool:
        return False

    monkeypatch.setattr(screening, "fleet_at", behind)
    screening._fleet.clear()
    with pytest.raises(OverloadedError) as e:
        asyncio.run(screening.require_open())
    assert e.value.extra["reason"] == "rollout_incomplete"
    assert e.value.extra["retry_after_s"] == 30
    screening._fleet.clear()


def test_a_sources_policy_wins_and_its_patterns_compile(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_secret_policy_default", "hold")
    assert screening.policy_for(None).policy == "hold"
    own = Controls(source_id="s1", secret_policy="refuse", secret_allow_patterns=("acme-\\d+",))
    pol = screening.policy_for(own, source_name="wiki")
    assert (pol.policy, pol.source_name) == ("refuse", "wiki")
    assert pol.allow[0].fullmatch("acme-12")
    assert screening.policy_for(Controls(source_id="s1")).policy == "hold"


def test_combined_marks_keep_an_extractions_spans_and_take_the_screens_again() -> None:
    text = "abc <!-- c --> def"
    low = HiddenSpan(hidden_text.passage_sha256("abc"), "low_contrast", "", 0, 3)
    stale = HiddenSpan(hidden_text.passage_sha256("def"), "markup_comment", "", 15, 18)
    fresh = screen.hidden_spans(text, "")
    out = screening.combined(HiddenMarks((low, stale), True), fresh, text)
    assert out is not None and out.checked
    assert [(s.reason, s.start) for s in out.spans] == [("low_contrast", 0), ("markup_comment", 4)]
    assert screening.combined(None, (), text) is None


def test_the_body_of_a_changed_text_sends_no_original(reads: dict[str, int]) -> None:
    body = KnowledgeUpsertInput(
        org=ORG,
        namespace=NS,
        source_uri="docs/a.md",
        content=f"x {CLOUD}",
        original_bytes_b64="aGk=",
        original_filename="a.txt",
        blob_content_type="text/plain",
    )
    out, s = asyncio.run(writes.screened_body(body))
    assert s.drop_original and out.content == "x [secret removed: cloud_key]"
    assert (out.original_bytes_b64, out.original_filename) == (None, "")
    plain = body.model_copy(update={"content": "nothing"})
    kept, _ = asyncio.run(writes.screened_body(plain))
    assert kept.original_bytes_b64 == "aGk="


def test_a_held_chunk_is_stored_without_a_vector_keys_or_hash() -> None:
    held = hidden_text.ChunkMark(hidden_text.HELD, "p", 1)
    chunks = [Chunk(idx=0, text=_held(CLOUD)), Chunk(idx=1, text="plain")]
    rows = chunk_store.build_chunk_rows(
        org=ORG,
        namespace=NS,
        source_uri="docs/a.md",
        title="",
        chunks=chunks,
        contexts=["", ""],
        embeddings=[[], [0.5, 0.5]],
        tags=[],
        metadata="{}",
        doc_version=1,
        revision=1,
        doc_format="markdown",
        embedding_model="m",
        embedding_dim=2,
        now=datetime(2026, 1, 1),
        author={"agent": "-", "user_id": "-", "session_id": "-", "source_class": "external"},
        hidden=[held, hidden_text.VISIBLE],
        hidden_spans=1,
    )
    h, v = rows
    assert (h["embedding"], h["embedding_dim"], h["keys"], h["content_sha256"]) == ([], 0, [], "")
    assert h["embed_last_error"] == screen.HELD_UNEMBEDDED and h["hidden"] == 1
    assert v["embedding_dim"] == 2 and v["embed_last_error"] == "" and v["content_sha256"]
    assert '"hidden_spans": 1' in v["chunk_metadata"]
    # a provider rebuild never embeds it
    assert provider_rebuild_batch._unembedded({"embed_last_error": h["embed_last_error"]})
    assert not provider_rebuild_batch._unembedded({"embed_last_error": ""})


def test_a_held_placeholder_is_never_shown_and_never_new_since_a_review() -> None:
    held = HiddenSpan("p1", hidden_text.HELD, "cloud_key", 0, 24)
    comment = HiddenSpan("p2", "markup_comment", "comment", 30, 40)
    assert hidden_text.excluded(held, visible={"p1"})
    assert hidden_text.mark_for(hidden_text.HELD, "p1", visible={"p1"}).hidden == 1
    assert hidden_text.new_since_review([held, comment], reviewed=()) == ["p2"]
    (mark,) = hidden_text.chunk_marks([(20, 35)], [held, comment])
    assert (mark.reason, mark.hidden) == (hidden_text.HELD, 1)


# ---- a source's secret settings ----


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


@pytest.fixture
def controls(fake: _Store, monkeypatch: pytest.MonkeyPatch) -> list[Controls]:
    """A source added, the gates open, its controls read and written as a list."""
    from server.knowledge.app import source_controls

    asyncio.run(app.handle_knowledge_source_add(_add()))
    written: list[Controls] = []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def stored(src: Any) -> StoredControls:
        return StoredControls(written[-1] if written else Controls(src.source_id), "")

    async def write(src: Any, c: Controls, **_: Any) -> None:
        written.append(c)

    monkeypatch.setattr(source_controls, "require_controls_fleet", nothing)
    monkeypatch.setattr(screening, "require_open", nothing)
    monkeypatch.setattr(source_controls, "stored_controls", stored)
    monkeypatch.setattr(source_controls, "write_controls", write)
    return written


def test_a_source_policy_and_patterns_are_written_and_the_same_value_writes_nothing(
    controls: list[Controls],
) -> None:
    asyncio.run(app.handle_knowledge_source_update(_update(secret_policy="hold")))
    assert controls[-1].secret_policy == "hold" and controls[-1].secret_allow_patterns == ()
    asyncio.run(app.handle_knowledge_source_update(_update(secret_allow_patterns=["acme-\\d+"])))
    last = controls[-1]
    assert (last.secret_policy, last.secret_allow_patterns) == ("hold", ("acme-\\d+",))
    asyncio.run(app.handle_knowledge_source_update(_update(secret_policy="hold")))
    assert len(controls) == 2


@pytest.mark.parametrize("built", [_worker_source, lambda: _CRAWL_SOURCE], ids=["worker", "crawl"])
def test_a_worker_and_a_crawl_source_take_a_policy_and_patterns(
    fake: _Store,
    controls: list[Controls],
    built: Any,
) -> None:
    src = dataclasses.replace(built(), org=ORG, namespace=NS)
    fake.rows[(ORG, NS, src.name)] = src
    body = KnowledgeSourceUpdateInput(
        org=ORG,
        namespace=NS,
        name=src.name,
        secret_policy="refuse",
        secret_allow_patterns=["acme-\\d+"],
    )
    asyncio.run(app.handle_knowledge_source_update(body))
    last = controls[-1]
    assert (last.source_id, last.secret_policy, last.secret_allow_patterns) == (
        src.source_id,
        "refuse",
        ("acme-\\d+",),
    )


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> TestClient:
    monkeypatch.setattr(settings, "auth_required", False)
    import server.transport.http as http

    monkeypatch.setattr(http, "emit_agent_event", lambda **kw: None)
    served = FastAPI()
    http.attach(served)
    return TestClient(served, raise_server_exceptions=False)


@pytest.mark.parametrize(
    ("patterns", "loc"),
    [(["acme-\\d+"] * 51, ["secret_allow_patterns"]), (["a" * 201], ["secret_allow_patterns", 0])],
    ids=["a-51st-pattern", "a-201-character-pattern"],
)
def test_allow_patterns_past_their_bounds_are_refused_before_the_handler(
    client: TestClient, patterns: list[str], loc: list[Any]
) -> None:
    body = {"org": ORG, "namespace": NS, "name": "design-decks", "secret_allow_patterns": patterns}
    r = client.post("/v1/knowledge.source.update", json=body)
    assert r.status_code == 422, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "VALIDATION_FAILED" and detail["errors"][0]["loc"] == loc
    # the bounds themselves are taken
    at = ["a" * screen.ALLOW_PATTERN_CHARS_MAX] * screen.ALLOW_PATTERNS_MAX
    assert len(_update(secret_allow_patterns=at).secret_allow_patterns or ()) == 50


def test_a_source_policy_beside_another_change_or_a_bad_pattern_is_refused(
    controls: list[Controls],
) -> None:
    with pytest.raises(LoomServerError) as e:
        asyncio.run(
            app.handle_knowledge_source_update(_update(secret_policy="hold", include=["pdf"]))
        )
    assert e.value.extra["reason"] == "screening_alone"
    with pytest.raises(LoomServerError):
        asyncio.run(app.handle_knowledge_source_update(_update(secret_allow_patterns=["(a"])))
    assert controls == []


def test_a_title_keeps_a_value_the_sources_allow_pattern_matches_whole(
    reads: dict[str, int],
) -> None:
    pol = screening.policy_for(Controls("s1", secret_allow_patterns=(re.escape(CLOUD),)))
    s = _screen(f"key {CLOUD}", title=f"t {CLOUD}", description=f"d {CLOUD}", policy=pol)
    assert (s.content, s.title, s.description) == (f"key {CLOUD}", f"t {CLOUD}", f"d {CLOUD}")
    assert screening.masked(f"t {CLOUD}") == "t [secret removed: cloud_key]"


def test_a_draft_masks_each_value_its_write_holds(reads: dict[str, int]) -> None:
    s = _screen(f"a {CLOUD} b {CLOUD} c", policy=screening.ScreenPolicy("hold"))
    assert (
        screening.draft_text(s) == "a [secret removed: cloud_key] b [secret removed: cloud_key] c"
    )
    plain = _screen("nothing held")
    assert screening.draft_text(plain) == "nothing held"


def _row(content: str) -> Any:
    return SimpleNamespace(content=content)


async def test_held_rows_are_retired_only_when_the_text_drops_a_placeholder_the_head_held(
    reads: dict[str, int], monkeypatch: pytest.MonkeyPatch
) -> None:
    deletes: list[dict[str, Any]] = []

    async def retire(org: str, ns: str, kept: Any, **_: Any) -> None:
        deletes.append(dict(kept))

    monkeypatch.setattr(held_items, "retire_absent", retire)
    hold = screening.ScreenPolicy("hold")
    first = await screening.screen_text(
        org=ORG,
        namespace=NS,
        source_uri="a",
        content=f"x {CLOUD}",
        title="",
        description="",
        policy=hold,
    )
    # a first hold over a head that held nothing, and a text that keeps the head's place
    await screening.retire_dropped(ORG, NS, {"a": (first, None), "b": (first, _row("plain"))})
    await screening.retire_dropped(ORG, NS, {"a": (first, _row(first.content))})
    assert deletes == []
    dropped = await screening.screen_text(
        org=ORG, namespace=NS, source_uri="a", content="x", title="", description="", policy=hold
    )
    await screening.retire_dropped(ORG, NS, {"a": (dropped, _row(first.content))})
    assert deletes == [{"a": ()}]


async def test_a_held_write_takes_back_the_rows_of_the_documents_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    taken: list[tuple[list[str], list[str]]] = []

    async def restore(inserted: Any, replaced: Any, **_: Any) -> None:
        taken.append(([r["source_uri"] for r in inserted], [r["source_uri"] for r in replaced]))
        if len(taken) > 1:
            raise RuntimeError("down")

    monkeypatch.setattr(held_items, "restore", restore)
    rows = [{"source_uri": "a"}, {"source_uri": "b"}]
    w = screening.HeldWrite(rows, [{"source_uri": "b"}])
    await w.undo({"b"})
    await w.undo()  # a failed take-back is logged: the write's own error answers
    assert taken == [(["b"], ["b"]), (["a", "b"], ["b"])]


async def _not_landed(
    monkeypatch: pytest.MonkeyPatch, refusal: BaseException
) -> list[tuple[str, Any]]:
    """`writes._store_text` of one row whose document insert raises `refusal`, its held
    rows' insert and take-back recorded."""
    seen: list[tuple[str, Any]] = []

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    async def insert_held(rows: Any, **_: Any) -> None:
        seen.append(("insert", [r["match_hmac"] for r in rows]))

    async def restore(inserted: Any, replaced: Any, **_: Any) -> None:
        seen.append(("restore", ([r["match_hmac"] for r in inserted], replaced)))

    async def insert_one(*_: Any, **__: Any) -> None:
        raise refusal

    monkeypatch.setattr(writes.chunk_writes, "insert_chunks", nothing)
    monkeypatch.setattr(writes, "_drop_own_chunks", nothing)
    monkeypatch.setattr(writes.documents_repo, "insert_one", insert_one)
    monkeypatch.setattr(held_items, "insert_held", insert_held)
    monkeypatch.setattr(held_items, "restore", restore)
    body = SimpleNamespace(org=ORG, namespace=NS, source_uri="docs/a.md")
    p = SimpleNamespace(
        body=body, now=datetime(2026, 1, 1), embedder=SimpleNamespace(model_name="m")
    )
    held = screening.HeldWrite([{"source_uri": "docs/a.md", "match_hmac": "h1"}], [{"x": 1}])
    with pytest.raises(type(refusal)):
        await writes._store_text(
            p,
            None,
            {"version": 5},
            [],
            None,
            None,
            built_from="",
            held=held,  # type: ignore[arg-type]
        )
    return seen


async def test_the_held_rows_of_a_row_that_did_not_land_are_taken_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = await _not_landed(monkeypatch, HeadMoved("docs/a.md"))
    assert seen == [("insert", ["h1"]), ("restore", (["h1"], [{"x": 1}]))]


async def test_the_held_rows_of_a_committed_row_stay(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = await _not_landed(monkeypatch, PublicationPending())
    assert seen == [("insert", ["h1"])]


# ---- what follows a stored write ----


def _head(content: str) -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri="docs/a.md",
        doc_id="00000000-0000-0000-0000-000000000001",
        content=content,
        version=3,
        revision=1,
        ingested_at=datetime(2026, 1, 1, tzinfo=UTC),
    )


@pytest.fixture
def retired(reads: dict[str, int], monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Chunk windows sized, every held-row statement stubbed, and each retirement
    recorded by the source_uris it names."""
    out: list[dict[str, Any]] = []

    async def nothing(*_: Any, **__: Any) -> Any:
        return []

    async def retire(org: str, ns: str, kept: Any, **_: Any) -> None:
        out.append(dict(kept))

    set_windows(monkeypatch, 300, 0.83)
    monkeypatch.setattr(held_items, "held_by_ref", nothing)
    monkeypatch.setattr(held_items, "stored_rows", nothing)
    monkeypatch.setattr(held_items, "insert_held", nothing)
    monkeypatch.setattr(held_items, "retire_absent", retire)
    return out


def _upsert(content: str, **kw: Any) -> Any:
    body = KnowledgeUpsertInput(
        org=ORG, namespace=NS, source_uri="docs/a.md", content=content, **kw
    )
    return asyncio.run(writes.handle_knowledge_upsert(body))


def test_a_value_is_counted_once_its_revision_is_stored_and_not_for_a_write_it_settles(
    retired: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the screen counts a value as it reads it, so a write that settles
    unchanged, as a source worker's put of an unchanged document does, counts its values
    on every turn."""
    store = _Documents(monkeypatch)
    with screening.sync_turn(screening.ScreenPolicy("redact")) as counts:
        _upsert(f"key {CLOUD}")
        assert _upsert(f"key {CLOUD}", expected_revision=1).outcome == "unchanged"
    assert len(store.documents) == 1 and (counts.masked, counts.held) == (1, 0)


def test_a_link_that_loses_a_credentials_signature_counts_as_a_masked_value(
    retired: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the screen takes a credential out of a link and counts nothing: every
    link it unsigns holds a value the detector read as a credential."""
    store = _Documents(monkeypatch)
    link = "https://files.example.com/a.pdf?X-Store-Signature=" + SIG + "&page=2"
    with screening.sync_turn(screening.ScreenPolicy("redact")) as counts:
        _upsert(f"see {link} now")
    assert store.documents[-1]["content"] == "see https://files.example.com/a.pdf?page=2 now"
    assert (counts.masked, counts.held) == (1, 0)


def test_a_retirement_that_fails_leaves_the_write_and_its_effects(
    retired: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    published: list[str] = []

    async def down(*_: Any, **__: Any) -> None:
        raise RuntimeError("the store is down")

    real = document_effects.after_publish

    async def after_publish(ctx: Any) -> Any:
        published.append(ctx.source_uri)
        return await real(ctx)

    store = _Documents(monkeypatch, _head(f"x {_held(CLOUD)} y"))
    monkeypatch.setattr(held_items, "retire_absent", down)
    monkeypatch.setattr(document_effects, "after_publish", after_publish)
    _upsert("x y")
    assert store.documents[-1]["content"] == "x y" and published == ["docs/a.md"]


def test_a_bulk_write_left_pending_retires_the_held_values_its_text_dropped(
    retired: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when only a bulk write that commits retires: one the delivery worker
    publishes leaves the held rows of the values its text dropped held for good."""
    store = _Documents(monkeypatch, _head(f"x {_held(CLOUD)} y"))

    async def pending(batch: Any, **_: Any) -> None:
        store.documents.extend(batch)
        raise PublicationPending()

    monkeypatch.setattr(writes.documents_repo, "insert_many", pending)
    entries = [{"source_uri": "docs/a.md", "content": "x y"}]
    with pytest.raises(PublicationPending):
        asyncio.run(
            writes.handle_knowledge_bulk_add(
                KnowledgeBulkAddInput(org=ORG, namespace=NS, entries=entries)
            )
        )
    assert retired == [{"docs/a.md": ()}]
