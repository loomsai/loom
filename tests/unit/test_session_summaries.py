"""Unit tests for the session-summary plane write side.

Two halves:
  - build_session_summary_row — the single source of truth for
    loom.session_summaries INSERT rows. Guards the RMT(version) silent-data-loss
    class (a write omits a column -> FINAL surfaces the schema DEFAULT over a
    prior real value).
  - _write_session_summary — the inline ingest writer. Stubs authoritative source
    heads, the embedder and the CH client to check complete fact rendering,
    row shape, date labels and skipped writes without network access.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock

import pytest

from server.memory.store import (
    SESSION_SUMMARY_PERSISTED_COLS,
    build_session_summary_row,
)

# ----------------------------------------------------------------------
# build_session_summary_row — mirror discipline
# ----------------------------------------------------------------------


def test_builder_emits_every_persisted_column() -> None:
    row = build_session_summary_row(org="o", namespace="n", session_id="s")
    # No column may be silently missing — that is the whole point (RMT trap).
    assert set(row) == set(SESSION_SUMMARY_PERSISTED_COLS)


def test_unknown_column_raises() -> None:
    # A typo'd column name is a bug, not a silently dropped value.
    with pytest.raises(ValueError, match="unknown columns"):
        build_session_summary_row(org="o", embeddings=[1, 2, 3])  # note the typo


def test_non_nullable_datetime_never_none() -> None:
    row = build_session_summary_row(org="o")
    # created_at is non-Nullable DateTime in the DDL; the builder must fill it so
    # an insert never sends NULL into a non-Nullable column.
    assert isinstance(row["created_at"], datetime)


def test_version_stamped_when_unset() -> None:
    row = build_session_summary_row(org="o")
    # ReplacingMergeTree(version): a re-ingest of the same session must win FINAL,
    # so an unset version is stamped from the nanosecond clock (non-zero).
    assert isinstance(row["version"], int)
    assert row["version"] > 0


def test_overrides_are_applied() -> None:
    row = build_session_summary_row(
        org="o",
        session_id="s1",
        summary_embedding=[0.1, 0.2],
        embedding_dim=2,
        key_facts=["a", "b"],
    )
    assert row["org"] == "o"
    assert row["session_id"] == "s1"
    assert row["summary_embedding"] == [0.1, 0.2]
    assert row["embedding_dim"] == 2
    assert row["key_facts"] == ["a", "b"]


def test_defaults_match_schema_for_omitted_columns() -> None:
    row = build_session_summary_row(org="o")
    assert row["summary_embedding"] == []
    assert row["key_facts"] == []
    assert row["valid_at"] is None
    assert row["tombstoned_at"] is None
    assert row["embedding_dim"] == 0
    assert row["agent"] == "-"
    assert row["user_id"] == "-"


@pytest.fixture
def writer(monkeypatch: Any, no_blacklisted_values: Any) -> Any:
    from server.memory import store
    from server.memory.app import digest_chain, session_summary
    from tests.unit.test_memory_verify import _row

    source = _row(
        namespace="n",
        agent="a",
        user_id="u",
        session_id="s",
        memory_key="known",
        value="current fact",
    )
    state = SimpleNamespace(
        written=[
            {
                "memory_id": source.memory_id,
                "memory_key": source.memory_key,
                "version": source.version,
            }
        ],
        extracted_facts=[{"memory_key": "uncommitted", "value": "retired transcript fact"}],
        messages=[{"role": "user", "content": "retired transcript fact"}],
        observation_date=None,
    )
    ch = SimpleNamespace(insert=AsyncMock(), query_all=AsyncMock(return_value=[]))
    from server.memory.store.rows import identity_key

    monkeypatch.setattr(
        "server.memory.store.summary_sources.memory_rows_by_identity_keys",
        AsyncMock(return_value={identity_key(source): source}),
    )
    read = AsyncMock(return_value=source)
    vector = AsyncMock(return_value=[1.0, 0.0])
    link = AsyncMock()
    monkeypatch.setattr(store, "get_by_id", read)
    monkeypatch.setattr(session_summary, "get_client", lambda: ch)
    monkeypatch.setattr(session_summary, "get_embedder", lambda: SimpleNamespace(model_name="fake"))
    monkeypatch.setattr(session_summary, "document_vector", vector)
    monkeypatch.setattr(digest_chain, "link_digest", link)
    inp = SimpleNamespace(
        org="o", namespace="n", agent="a", user_id="u", session_id="s", run_id="run"
    )
    return SimpleNamespace(
        input=inp, state=state, source=source, ch=ch, read=read, vector=vector, link=link
    )


async def test_digest_contains_only_committed_current_sources(writer: Any) -> None:
    from server.memory.app.session_summary import _write_session_summary

    await _write_session_summary(writer.input, writer.state)
    table, rows = writer.ch.insert.call_args.args
    assert table == "loom.session_summaries"
    row = rows[0]
    assert set(row) == set(SESSION_SUMMARY_PERSISTED_COLS)
    assert row["summary_text"] == "current fact"
    assert row["key_facts"] == ["current fact"]
    assert row["derived_from"] == ["known"]
    assert "retired transcript fact" not in str(row)
    assert row["run_id"] == "run"
    writer.vector.assert_awaited_once_with(ANY, "current fact", path="memory")
    writer.link.assert_awaited_once()


@pytest.mark.parametrize(
    "change",
    [
        {"status": "rejected"},
        {"status": "proposed"},
        {"sensitivity": "high"},
        {"version": 101},
        {"session_id": "another-session"},
        {"value_truncated": True},
    ],
)
async def test_unqualified_sources_are_not_embedded_or_written(writer: Any, change: Any) -> None:
    from server.memory.app.session_summary import _write_session_summary

    writer.read.return_value = writer.source.model_copy(update=change)
    await _write_session_summary(writer.input, writer.state)
    writer.ch.insert.assert_not_awaited()
    writer.vector.assert_not_awaited()


async def test_no_committed_fact_produces_no_digest(writer: Any) -> None:
    from server.memory.app.session_summary import _write_session_summary

    writer.state.written = []
    await _write_session_summary(writer.input, writer.state)
    writer.read.assert_not_awaited()
    writer.ch.insert.assert_not_awaited()


async def test_a_source_read_failure_is_reported_to_the_projection_caller(writer: Any) -> None:
    from server.memory.app.session_summary import _write_session_summary

    writer.read.side_effect = TimeoutError("authority unavailable")
    with pytest.raises(TimeoutError):
        await _write_session_summary(writer.input, writer.state)
    writer.ch.insert.assert_not_awaited()


async def test_digest_cap_keeps_whole_facts_instead_of_partial_provenance(
    writer: Any, monkeypatch: Any
) -> None:
    from server.memory.app.session_summary import _write_session_summary
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_session_digest_max_input_chars", 500)
    writer.read.return_value = writer.source.model_copy(update={"value": "x" * 501})
    await _write_session_summary(writer.input, writer.state)
    writer.ch.insert.assert_not_awaited()
    writer.vector.assert_not_awaited()


async def test_a_missing_observation_date_stays_undated(writer: Any) -> None:
    from server.memory.app.session_summary import _write_session_summary

    await _write_session_summary(writer.input, writer.state)
    assert writer.ch.insert.call_args.args[1][0]["valid_at"] is None


async def test_a_source_removed_while_embedding_is_not_published(writer, monkeypatch):
    from server.memory.app.session_summary import _write_session_summary

    async def removed_during_embedding(*args, **kwargs):
        monkeypatch.setattr(
            "server.memory.store.summary_sources.memory_rows_by_identity_keys",
            AsyncMock(return_value={}),
        )
        return [1.0, 0.0]

    monkeypatch.setattr(
        "server.memory.app.session_summary.document_vector", removed_during_embedding
    )
    await _write_session_summary(writer.input, writer.state)
    writer.ch.insert.assert_not_awaited()
    writer.link.assert_not_awaited()


async def test_a_current_source_after_many_missing_candidates_can_still_form_a_digest(writer):
    from server.memory.app.session_summary import _write_session_summary

    committed = writer.state.written[0]
    writer.state.written = [dict(memory_id=f"missing-{i}", version=100) for i in range(48)] + [
        committed
    ]
    writer.read.side_effect = [None] * 48 + [writer.source]
    await _write_session_summary(writer.input, writer.state)
    assert writer.read.await_count == 49
    assert writer.ch.insert.call_args.args[1][0]["key_facts"] == [writer.source.value]


# ----------------------------------------------------------------------
# A session handed off in several calls: the digest keeps its earliest facts
# ----------------------------------------------------------------------


def _fact(key: str, value: str) -> Any:
    """A committed row of the fixture's session, with an id of its own."""
    from tests.unit.test_memory_verify import _row

    return _row(
        memory_id=f"id-{key}",
        namespace="n",
        agent="a",
        user_id="u",
        session_id="s",
        memory_key=key,
        value=value,
    )


def _session(writer: Any, monkeypatch: Any, rows: list[Any]) -> list[dict[str, Any]]:
    """Serve `rows` as the session's committed rows, by id and by identity key, and
    keep each digest the writer inserts as the session's stored digest. Returns the
    inserted digest rows, oldest first."""
    from server.memory.store.rows import identity_key

    inserted: list[dict[str, Any]] = []

    async def heads(keys: Any, **_: Any) -> dict[Any, Any]:
        live = {identity_key(row): row for row in rows if row.tombstoned_at is None}
        return {key: live[key] for key in keys if key in live}

    async def stored(sql: str, **_: Any) -> list[dict[str, Any]]:
        return inserted[-1:] if "loom.session_summaries" in sql else []

    async def insert(table: str, batch: list[dict[str, Any]], **_: Any) -> None:
        inserted.extend(batch)

    monkeypatch.setattr("server.memory.store.summary_sources.memory_rows_by_identity_keys", heads)
    writer.read.side_effect = lambda memory_id, **_: next(
        (row for row in rows if row.memory_id == memory_id), None
    )
    writer.ch.query_all = AsyncMock(side_effect=stored)
    writer.ch.insert = AsyncMock(side_effect=insert)
    return inserted


def _written(*rows: Any) -> list[dict[str, Any]]:
    return [
        {"memory_id": row.memory_id, "memory_key": row.memory_key, "version": row.version}
        for row in rows
    ]


async def test_a_second_hand_off_keeps_the_sessions_earlier_facts(
    writer: Any, monkeypatch: Any
) -> None:
    from server.memory.app.session_summary import _write_session_summary

    first, second = _fact("first", "the deploy runs on Tuesday"), _fact("second", "the fix is in")
    inserted = _session(writer, monkeypatch, [first, second])
    writer.state.written = _written(first)
    await _write_session_summary(writer.input, writer.state)
    writer.state.written = _written(second)
    await _write_session_summary(writer.input, writer.state)
    # The stored digest holds the first call's fact ahead of the second's, not the
    # second call's rows alone.
    assert inserted[-1]["derived_from"] == ["first", "second"]
    assert inserted[-1]["key_facts"] == ["the deploy runs on Tuesday", "the fix is in"]
    assert inserted[-1]["summary_text"] == "the deploy runs on Tuesday\nthe fix is in"


async def test_two_windows_build_the_digest_one_hand_off_builds(
    writer: Any, monkeypatch: Any
) -> None:
    from server.memory.app.session_summary import _write_session_summary

    rows = [_fact(f"k{i}", f"fact number {i}") for i in range(8)]
    whole = _session(writer, monkeypatch, rows)
    writer.state.written = _written(*rows)
    await _write_session_summary(writer.input, writer.state)
    windows = _session(writer, monkeypatch, rows)
    for window in (rows[:3], rows[3:5], rows[5:]):
        writer.state.written = _written(*window)
        await _write_session_summary(writer.input, writer.state)
    # The same keys in the same order, to the same cap of six facts.
    assert whole[-1]["derived_from"] == [f"k{i}" for i in range(6)]
    assert windows[-1]["derived_from"] == whole[-1]["derived_from"]
    assert windows[-1]["key_facts"] == whole[-1]["key_facts"]
    assert windows[-1]["summary_text"] == whole[-1]["summary_text"]


async def test_an_unchanged_digest_is_not_rewritten(writer: Any, monkeypatch: Any) -> None:
    from server.memory.app.session_summary import _write_session_summary

    rows = [_fact(f"k{i}", f"fact number {i}") for i in range(7)]
    inserted = _session(writer, monkeypatch, rows)
    writer.state.written = _written(*rows[:6])
    await _write_session_summary(writer.input, writer.state)
    assert len(inserted) == 1
    writer.vector.reset_mock()
    writer.link.reset_mock()
    # A row committed again and a row past the cap of six add no key: nothing is
    # embedded, written or linked.
    for again in (rows[:1], rows[6:]):
        writer.state.written = _written(*again)
        await _write_session_summary(writer.input, writer.state)
    assert len(inserted) == 1
    writer.vector.assert_not_awaited()
    writer.link.assert_not_awaited()


async def test_an_unchanged_digest_is_still_refused_by_a_later_blacklist_pattern(
    writer: Any, monkeypatch: Any
) -> None:
    from server.memory.app import blacklist_guard
    from server.memory.app.session_summary import _write_session_summary

    first = _fact("first", "the deploy runs on Tuesday")
    inserted = _session(writer, monkeypatch, [first])
    writer.state.written = _written(first)
    await _write_session_summary(writer.input, writer.state)
    checked: list[str] = []

    async def refuse(rows: Any, *, policy: Any = None) -> dict[Any, Any]:
        checked.extend(row["value"] for row in rows)
        raise PermissionError("blacklisted")

    monkeypatch.setattr(blacklist_guard, "enforce_rows", refuse)
    # The digest is not written again, and its text is still put to the blacklist: a
    # call that skipped the check would report a refused digest as projected.
    with pytest.raises(PermissionError):
        await _write_session_summary(writer.input, writer.state)
    assert checked == ["the deploy runs on Tuesday"]
    assert len(inserted) == 1


async def test_a_tombstoned_earlier_fact_leaves_the_digest(writer: Any, monkeypatch: Any) -> None:
    from server.memory.app.session_summary import _write_session_summary

    gone, kept, new = (_fact(key, f"the {key} fact") for key in ("gone", "kept", "new"))
    rows = [gone, kept, new]
    inserted = _session(writer, monkeypatch, rows)
    writer.state.written = _written(gone, kept)
    await _write_session_summary(writer.input, writer.state)
    assert inserted[-1]["derived_from"] == ["gone", "kept"]
    rows[0] = gone.model_copy(update={"tombstoned_at": datetime(2020, 1, 1)})
    writer.state.written = _written(new)
    await _write_session_summary(writer.input, writer.state)
    assert inserted[-1]["derived_from"] == ["kept", "new"]
    assert inserted[-1]["key_facts"] == ["the kept fact", "the new fact"]


async def test_a_revised_earlier_fact_is_rewritten_in_its_place(
    writer: Any, monkeypatch: Any
) -> None:
    from server.memory.app.session_summary import _write_session_summary

    first, second = _fact("first", "the deploy runs on Tuesday"), _fact("second", "the fix is in")
    rows = [first, second]
    inserted = _session(writer, monkeypatch, rows)
    writer.state.written = _written(first, second)
    await _write_session_summary(writer.input, writer.state)
    revised = first.model_copy(update={"value": "the deploy runs on Thursday", "version": 101})
    rows[0] = revised
    writer.state.written = _written(revised)
    await _write_session_summary(writer.input, writer.state)
    # The keys are the stored ones and the text is the row's current one: a digest
    # left with the old text would no longer match its source.
    assert inserted[-1]["derived_from"] == ["first", "second"]
    assert inserted[-1]["key_facts"] == ["the deploy runs on Thursday", "the fix is in"]


async def test_a_call_that_wrote_nothing_leaves_the_stored_digest(
    writer: Any, monkeypatch: Any
) -> None:
    from server.memory.app.session_summary import _write_session_summary

    first = _fact("first", "the deploy runs on Tuesday")
    inserted = _session(writer, monkeypatch, [first])
    writer.state.written = _written(first)
    await _write_session_summary(writer.input, writer.state)
    reads = writer.ch.query_all.await_count
    writer.state.written = []
    await _write_session_summary(writer.input, writer.state)
    assert len(inserted) == 1
    assert writer.ch.query_all.await_count == reads


async def test_a_call_that_names_no_session_builds_its_own_digest(
    writer: Any, monkeypatch: Any
) -> None:
    from server.memory.app.session_summary import _write_session_summary

    writer.input.session_id = "-"
    rows = [
        _fact(key, value).model_copy(update={"session_id": "-"})
        for key, value in (("first", "the deploy runs on Tuesday"), ("second", "the fix is in"))
    ]
    inserted = _session(writer, monkeypatch, rows)
    for row in rows:
        writer.state.written = _written(row)
        await _write_session_summary(writer.input, writer.state)
    # No session, so no session's digest is carried from one call to the next.
    assert [row["derived_from"] for row in inserted] == [["first"], ["second"]]
