"""The statements of session search (server.knowledge.store.session_lexical)."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest

from server.knowledge.domain.session_reach import NamespaceReach, Reach, delete_verdict
from server.knowledge.store import session_lexical as S
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.session_reach_fakes import everyone


class Recorder:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any):
        self.calls.append((" ".join(sql.split()), dict(params or {}), kw))
        return self.rows


def _filter(**kw: Any) -> S.TurnFilter:
    return S.TurnFilter(org="o", namespaces=["ns"], reach=everyone("ns"), **kw)


def _select_list(sql: str) -> str:
    return sql.split("SELECT ", 1)[1].split(" FROM ", 1)[0]


async def test_the_ranking_narrows_through_the_text_index_and_returns_keys_only() -> None:
    ch = Recorder()
    scoring = S.Scoring(tokens=["econnreset"], idfs=[4.2], avgdl=0.4)
    await S.rank_conversations(
        _filter(narrow="any", narrow_tokens=["econnreset"], named_session=True),
        scoring,
        window=42,
        order="relevance",
        ch=ch,
    )
    [(sql, params, kw)] = ch.calls
    assert "hasAnyTokens(lowerUTF8(content), {narrow:Array(String)})" in sql
    assert "role IN ('user', 'assistant')" in sql and "tombstoned_at IS NULL" in sql
    assert "thread_id NOT IN ('', '-')" in sql
    assert "ORDER BY lexical DESC, ts DESC" in sql
    assert "LIMIT 1 BY namespace, thread_id, msg_id, h LIMIT {window:UInt32}" in sql
    # keys and the score, never the text: the page reads that for its own turns
    assert " content," not in _select_list(sql) and "content AS" not in sql
    assert params["narrow"] == ["econnreset"] and params["window"] == 42
    assert (params["toks"], params["idfs"]) == (["econnreset"], [4.2])
    assert params["avgdl"] == 1.0  # a corpus of short turns never divides by less than 1
    assert kw == {"settings": {"query_plan_direct_read_from_text_index": 0}}


async def test_the_ranking_without_statistics_lists_the_newest_unscored() -> None:
    ch = Recorder()
    await S.rank_conversations(_filter(), None, window=10, order="recent", ch=ch)
    [(sql, params, kw)] = ch.calls
    assert "toFloat32(0) AS lexical" in sql and "ORDER BY ts DESC" in sql
    assert "splitByNonAlpha" not in sql and "toks" not in params
    assert kw == {}


async def test_a_phrase_needs_all_its_tokens_and_its_pattern() -> None:
    ch = Recorder()
    f = _filter(phrase_tokens=["connection", "reset"], phrase_re=r"\bconnection\s+reset\b")
    await S.rank_conversations(f, None, window=10, order="recent", ch=ch)
    sql, params, _ = ch.calls[0]
    assert "hasAllTokens(lowerUTF8(content), {ptoks:Array(String)})" in sql
    assert "match(lowerUTF8(content), {pre:String})" in sql
    assert params["ptoks"] == ["connection", "reset"]
    # the partition count reads the index alone: no pattern, no floor
    await S.candidate_partitions(replace(f, partition_floor="202611"), ch=ch)
    sql, params, kw = ch.calls[1]
    assert "hasAllTokens(lowerUTF8(content)" in sql and "match(" not in sql
    assert "_partition_id >=" not in sql and "pfloor" not in params
    assert "GROUP BY p ORDER BY p DESC" in sql
    assert kw == {"settings": {"query_plan_direct_read_from_text_index": 1}}


async def test_the_filters_bind_their_values() -> None:
    ch = Recorder()
    since = datetime(2026, 11, 1, tzinfo=UTC)
    until = datetime(2026, 11, 30, 23, 59, 59, 999000, tzinfo=timezone(timedelta(hours=2)))
    f = _filter(
        since=since,
        until=until,
        agent="bot",
        thread_id="t-1",
        role="user",
        run_id="r",
        user_id="u",
        saved_only=True,
        partition_floor="202611",
    )
    await S.rank_conversations(f, None, window=10, order="recent", ch=ch)
    sql, params, _ = ch.calls[0]
    assert "ts >= {since:DateTime64(3, 'UTC')}" in sql
    assert "ts <= {until:DateTime64(3, 'UTC')}" in sql
    # milliseconds kept, in UTC: the driver would cut a datetime to the second
    assert (params["since"], params["until"]) == (
        "2026-11-01 00:00:00.000",
        "2026-11-30 21:59:59.999",
    )
    for column, value in [
        ("agent", "bot"),
        ("thread_id", "t-1"),
        ("role", "user"),
        ("run_id", "r"),
        ("user_id", "u"),
    ]:
        assert f"{column} = {{eq_{column}:String}}" in sql and params[f"eq_{column}"] == value
    assert "is_saved" in sql and "_partition_id >= {pfloor:String}" in sql


async def test_mine_reads_only_the_callers_writers() -> None:
    ch = Recorder()
    reach = Reach(
        me="human:me@x",
        mine=("human:me@x",),
        by_ns={
            "ns": NamespaceReach(
                "ns", everyone=True, own=False, recording=True, not_before_s=0, owner_email=""
            )
        },
    )
    await S.rank_conversations(
        S.TurnFilter(org="o", namespaces=["ns"], reach=reach, mine=True),
        None,
        window=10,
        order="recent",
        ch=ch,
    )
    sql, params, _ = ch.calls[0]
    assert "writer IN {reach_writers:Array(String)} AND writer != ''" in sql
    assert (params["reach_everyone"], params["reach_mine_ns"]) == ([], ["ns"])
    assert params["reach_writers"] == ["human:me@x"]


async def test_turn_numbers_read_the_page_sessions_once() -> None:
    ch = Recorder()
    assert await S.conversation_turn_numbers("o", [], ch=ch) == [] and ch.calls == []
    keys = [("ns", "t", "m2"), ("ns", "t", "m1"), ("ns", "t", "m1")]
    await S.conversation_turn_numbers("o", keys, ch=ch)
    sql, params, _ = ch.calls[0]
    assert params["pairs"] == [("ns", "t")]
    assert params["keys"] == [("ns", "t", "m1"), ("ns", "t", "m2")]
    # deleted turns are numbered, only live ones served
    assert "countIf(tombstoned_at IS NULL) > 0 AS live" in sql and sql.endswith("AND live")
    assert "ORDER BY first_ts, msg_id, h" in sql


async def test_thread_titles_key_by_namespace_and_thread() -> None:
    ch = Recorder([{"namespace": "ns", "thread_id": "t", "title": "Deploy"}])
    assert await S.thread_titles("o", [], ch=ch) == {}
    assert await S.thread_titles("o", [("ns", "t"), ("ns", "t")], ch=ch) == {("ns", "t"): "Deploy"}
    assert ch.calls[0][1]["pairs"] == [("ns", "t")]


@pytest.mark.parametrize("term", ["hasAnyTokens", "hasAllTokens", "match"])
def test_every_index_predicate_spells_the_indexed_expression(term: str) -> None:
    params: dict[str, Any] = {}
    terms = S.where(
        _filter(
            narrow="all" if term == "hasAllTokens" else "any",
            narrow_tokens=["a"],
            phrase_re="a" if term == "match" else "",
        ),
        params,
    )
    assert any(t.startswith(f"{term}(lowerUTF8(content),") for t in terms)


async def test_the_evidence_ranking_reads_kept_messages_once_each() -> None:
    ch = Recorder()
    scoring = S.Scoring(tokens=["budget"], idfs=[2.0], avgdl=9.0)
    f = _filter(
        narrow="any",
        narrow_tokens=["budget"],
        named_session=True,
        exclude_thread="now",
        repo="2b36",
        since=datetime(2026, 11, 1),
    )
    await S.rank_evidence(f, scoring, window=7, order="relevance", counted=["budget"], ch=ch)
    [(sql, params, kw)] = ch.calls
    assert "FROM loom.memory_evidence" in sql and "FINAL" not in sql
    assert "hasAnyTokens(content_lc, {narrow:Array(String)})" in sql
    assert "source_type = 'message'" in sql and "session_id NOT IN ('', '-')" in sql
    assert "session_id != {not_session:String}" in sql and params["not_session"] == "now"
    assert "JSONExtractString(metadata, 'repo') = {repo:String}" in sql and params["repo"] == "2b36"
    # a naive datetime is UTC, on the evidence's own time column
    assert "observed_at >= {since:DateTime64(3, 'UTC')}" in sql
    assert params["since"] == "2026-11-01 00:00:00.000"
    assert "ORDER BY lexical DESC, observed_at DESC" in sql
    assert "LIMIT 1 BY namespace, session_id, role, content_sha256" in sql
    assert "arraySum(t -> has(words, t), {counted:Array(String)}) AS matched" in sql
    assert " content," not in _select_list(sql)
    assert kw == {"settings": {"query_plan_direct_read_from_text_index": 0}}


async def test_the_partition_count_reads_the_table_it_caps() -> None:
    ch = Recorder()
    await S.candidate_partitions(
        _filter(narrow="all", narrow_tokens=["a"]), table=S.EVIDENCE, ch=ch
    )
    sql, _, _ = ch.calls[0]
    assert "FROM loom.memory_evidence" in sql and "hasAllTokens(content_lc," in sql


async def test_sessions_with_conversations_reads_each_pair_once() -> None:
    ch = Recorder([{"namespace": "ns", "thread_id": "t"}])
    assert await S.sessions_with_conversations("o", [], ch=ch) == set() and ch.calls == []
    got = await S.sessions_with_conversations("o", [("ns", "t"), ("ns", "s"), ("ns", "t")], ch=ch)
    assert got == {("ns", "t")}
    sql, params, _ = ch.calls[0]
    # deleted rows count too: a session is served from its recording or not at all
    assert "tombstoned_at" not in sql and params["pairs"] == [("ns", "s"), ("ns", "t")]


async def test_evidence_turn_numbers_count_each_turn_by_its_first_copy() -> None:
    ch = Recorder()
    assert await S.evidence_turn_numbers("o", [], ch=ch) == [] and ch.calls == []
    await S.evidence_turn_numbers(
        "o", [("ns", "s", "user", "ab"), ("ns", "s", "user", "ab")], ch=ch
    )
    sql, params, _ = ch.calls[0]
    assert params["pairs"] == [("ns", "s")] and params["keys"] == [("ns", "s", "user", "ab")]
    assert (
        "ORDER BY created_at, idx, evidence_id LIMIT 1 BY namespace, session_id, role, content_sha256"
        in sql
    )
    # only the page's turns carry their text through the numbering
    on_page = "(namespace, session_id, toString(role), toString(content_sha256)) IN {keys:"
    assert (
        f"if({on_page}Array(Tuple(String, String, String, String))}}, content, '') AS turn_text"
        in sql
    )


async def test_the_evidence_page_collapses_copies_before_it_cuts() -> None:
    ch = Recorder()
    cursor = (datetime(2026, 11, 2), "0f0e0d0c-0000-0000-0000-000000000001")
    await S.evidence_page(
        _filter(), None, counted=[], order="recent", limit=21, cursor=cursor, ch=ch
    )
    sql, params, _ = ch.calls[0]
    inner, outer = sql.split("LIMIT 1 BY namespace, session_id, role, content_sha256")
    assert "ORDER BY created_at, evidence_id" in inner
    assert "WHERE (observed_at, evidence_id) < ({cur_ts:DateTime}, {cur_id:UUID})" in outer
    assert "ORDER BY observed_at DESC, evidence_id DESC" in outer
    assert "AS eid" in sql and "AS observed" in sql and "AS evidence_id" not in sql
    assert (params["lim"], params["off"]) == (21, 0)
    # a relevance page is cut by offset, never by the keyset
    await S.evidence_page(
        _filter(), None, counted=[], order="relevance", limit=5, offset=10, cursor=cursor, ch=ch
    )
    sql, params, _ = ch.calls[1]
    assert "cur_ts" not in params and params["off"] == 10
    assert "ORDER BY lexical DESC, observed_at DESC, evidence_id DESC" in sql


async def test_the_evidence_count_counts_each_turn_once() -> None:
    ch = Recorder([{"n": 4}])
    assert await S.evidence_count(_filter(role="user"), ch=ch) == 4
    sql, params, _ = ch.calls[0]
    assert "uniqExact(namespace, session_id, role, content_sha256) AS n" in sql
    assert params["eq_role"] == "user"


async def test_the_evidence_reads_inside_the_reach_and_its_retention_window() -> None:
    ch = Recorder()
    reach = Reach(
        me="human:me@x",
        mine=("human:me@x",),
        by_ns={
            "ns": NamespaceReach(
                "ns", everyone=False, own=False, recording=False, not_before_s=1, owner_email=""
            )
        },
    )
    f = S.TurnFilter(org="o", namespaces=["ns"], reach=reach)
    await S.evidence_count(f, ch=ch)
    sql, params, _ = ch.calls[0]
    assert "writer IN {reach_writers:Array(String)} AND writer != ''" in sql
    assert params["reach_mine_ns"] == ["ns"] and params["reach_floor_ns"] == ["ns"]
    # the retention window is on the evidence's own time column
    assert "toUnixTimestamp(observed_at) >= transform(toString(namespace)" in sql


async def test_session_writers_read_every_row_of_the_session() -> None:
    ch = Recorder([{"namespace": "ns", "session_id": "t", "writer": "human:a"}])
    assert await S.session_writers("o", [], ch=ch) == {} and ch.calls == []
    got = await S.session_writers("o", [("ns", "t"), ("ns", "s"), ("ns", "t")], ch=ch)
    assert got == {("ns", "t"): {"human:a"}}
    sql, params, _ = ch.calls[0]
    # deleted rows count too: a writer deletes only a session that was all theirs
    assert "tombstoned_at" not in sql and params["pairs"] == [("ns", "s"), ("ns", "t")]
    assert "FROM loom.conversations" in sql and "FROM loom.memory_evidence" in sql
    assert "FROM loom.conversation_embeddings" in sql


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse is not installed")
async def test_session_writers_against_the_schema() -> None:
    ch = LocalCH(
        ddl("conversations"),
        # the writers read never touches the vector; without its codec the table
        # needs no setting that differs by ClickHouse version
        ddl("conversation_embeddings").replace(" CODEC(Quantized('rabitq', 3072, 0))", ""),
        ddl("memory_evidence"),
        "INSERT INTO loom.conversations (org, namespace, agent, thread_id, msg_id, role,"
        " writer, tombstoned_at) VALUES"
        " ('o', 'ns', 'a', 't', 'm1', 'user', 'human:a', NULL),"
        " ('o', 'ns', 'b', 't', 'm2', 'user', 'human:b', now()),"
        " ('o', 'ns', 'a', 'u', 'm1', 'user', 'human:a', NULL),"
        " ('x', 'ns', 'a', 't', 'm3', 'user', 'human:x', NULL)",
        # the other writer's turn of `u` expired by retention; its embedding is left
        "INSERT INTO loom.conversation_embeddings (org, namespace, agent, thread_id, msg_id,"
        " role, embedding_model, writer, embedding)"
        " SELECT org, 'ns', 'c', 'u', 'm9', 'user', 'model', writer, arrayWithConstant(3072, 0.)"
        " FROM values('org String, writer String', ('o', 'human:c'), ('x', 'human:x'))",
        "INSERT INTO loom.memory_evidence (org, namespace, session_id, writer) VALUES"
        " ('o', 'ns', 't', ''), ('o', 'ns', 'v', 'human:a')",
    )
    asked = [("ns", "t"), ("ns", "u"), ("ns", "v"), ("ns", "w")]
    got = await S.session_writers("o", asked, ch=ch)
    # a deleted turn, an embedding whose turn expired and an unrecorded kept turn are
    # writers too; another org's are not
    assert got == {
        ("ns", "t"): {"human:a", "human:b", ""},
        ("ns", "u"): {"human:a", "human:c"},
        ("ns", "v"): {"human:a"},
    }
    # so human:a wrote only part of `u`
    assert delete_verdict(got[("ns", "u")], ("human:a",), admin=False) == "part"
