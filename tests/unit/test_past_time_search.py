"""The search at another time without a store: the fusion of its two legs, the search
when the embedder fails or the history is behind, and the statements it builds."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_search import MemorySearchInput
from server.memory.app import past_time as reads
from server.memory.app.search import past_time
from server.memory.store import past_time_search as store
from server.memory.store.past_time import KeyId, ScopeQuery
from server.memory.store.past_time_search import Candidate, SearchSet
from server.memory.store.rows import MemoryRow
from server.observability import degradations
from tests.unit.test_past_time_read import INSTANTS, KEY, NOW, _bounds, _head, _row, _stub

A, B, C = (("a", "-", "-", key) for key in ("alpha", "beta", "gamma"))


@pytest.fixture(autouse=True)
def _every_head_has_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """The scopes these tests stub hold a history row of every head. A test of a head
    the history holds no row of sets its own heads."""

    async def _none(*_a: Any, **_k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(reads.store, "heads_behind", _none)


def test_fuse_orders_by_reciprocal_rank() -> None:
    """A key both legs return outranks a key one leg returns; a missing leg adds 0; a
    key only the words leg returned has no distance; ties break by key."""
    by_vector = [Candidate(A, "sha-a", 0.1), Candidate(B, "sha-b", 0.4)]
    by_words = [Candidate(B, "sha-b", 9.0), Candidate(C, "sha-c", 3.0)]
    fused = past_time.fuse(by_vector, by_words, 1.0)
    assert [f.key for f in fused] == [B, A, C]
    assert fused[0].score == pytest.approx(1 / 62 + 1 / 61)
    assert fused[1].score == pytest.approx(1 / 61) and fused[2].score == pytest.approx(1 / 62)
    assert [f.distance for f in fused] == [0.4, 0.1, None]
    assert [f.sha for f in fused] == ["sha-b", "sha-a", "sha-c"]
    # The words leg weighs what today's `rrf` mode weighs it.
    assert past_time.fuse([], by_words, 0.5)[0].score == pytest.approx(0.5 / 61)
    assert past_time.fuse([], [], 1.0) == []


class _Embedder:
    model_name = "m"

    def __init__(self, fails: bool) -> None:
        self.fails, self.calls = fails, 0

    async def embed(self, text: str) -> list[float]:
        self.calls += 1
        if self.fails:
            raise RuntimeError("provider down")
        return [0.5, 0.5]


def _input(**fields: Any) -> MemorySearchInput:
    return MemorySearchInput(org="o", namespace="n", query="when does it ship", **fields)


def _one_key_held(monkeypatch: pytest.MonkeyPatch, embedder: _Embedder) -> list[str]:
    """A namespace whose history holds one key, which each leg returns; the measure of
    each leg the search sends is appended to the list returned."""
    _stub(monkeypatch, "none", served=True)
    sent: list[str] = []

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        sent.append(measure)
        return [Candidate(KEY, "abc", 0.2 if measure == "value_distance" else 2.0)]

    async def _no_codes(_limit: int) -> str:
        return ""

    async def _shares_nothing(*_a: Any) -> reads.SharedSet:
        return reads.SharedSet()

    monkeypatch.setattr(reads, "shared_at", _shares_nothing)
    monkeypatch.setattr(store, "candidates", _candidates)
    monkeypatch.setattr(store, "codes_settings", _no_codes)
    monkeypatch.setattr(past_time, "get_embedder", lambda: embedder)
    monkeypatch.setattr(past_time, "_schedule_exposure", lambda *_a: None)
    return sent


async def test_embedder_down_words_leg_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the embedder failing the search does not fail: the vector leg is not sent,
    the words leg answers, `degraded` names the provider, and the coverage lists `cut`,
    so `complete` is false. With the embedder up the same search is complete."""
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    sent = _one_key_held(monkeypatch, _Embedder(fails=True))
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert sent == ["score"]
    assert [(h.memory_key, h.matched_on, h.content_excerpt) for h in out.results] == [
        ("k", "words", "v (#k)")
    ]
    assert [d for d in out.degraded if d.startswith("embedder: words_leg_only")]
    assert out.coverage is not None and out.coverage.complete is False
    assert [(g.kind, g.reason) for g in out.coverage.gaps] == [("memory", "cut")]

    sent = _one_key_held(monkeypatch, _Embedder(fails=False))
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert sent == ["value_distance", "score"]
    assert [h.matched_on for h in out.results] == ["vector"] and out.degraded == []
    assert out.coverage is not None and out.coverage.complete is True


@pytest.mark.parametrize(("agent", "noted"), [("*", False), ("-", False), ("cc", True)])
async def test_a_past_time_search_narrowed_to_an_agent_says_so_when_it_abstains(
    monkeypatch: pytest.MonkeyPatch, agent: str, noted: bool
) -> None:
    from tests.unit.test_search_abstain_score_contract import AGENT_NOTE

    _one_key_held(monkeypatch, _Embedder(fails=False))

    async def _nothing(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        return []

    monkeypatch.setattr(store, "candidates", _nothing)
    with degradations.unit():
        out = await past_time.search_at(_input(agent=agent), INSTANTS)
    base = "nothing recorded at the time asked matches the query"
    assert (out.abstain, out.abstain_code) == (True, "no_match")
    assert out.abstain_reason == (base + AGENT_NOTE if noted else base)


async def test_a_search_counts_a_head_the_history_holds_no_row_of(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The legs rank rows of the history, so a key whose first write was cut off before
    its history row is no candidate. The search reads the heads with no history in its
    scope and lists `pending` with their number; an answer that says it is complete
    while it cannot return the key fails."""
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    _one_key_held(monkeypatch, _Embedder(fails=False))
    scopes: list[ScopeQuery] = []

    async def _heads(query: ScopeQuery, _record_ns: int, **_k: Any) -> Any:
        scopes.append(query)
        return {("a", "-", "-", "cut"): _head(INSTANTS.record_ns - 1)}

    async def _no_fence(*_a: Any, **_k: Any) -> reads.Fence:
        return reads.Fence()

    monkeypatch.setattr(reads.store, "heads_behind", _heads)
    monkeypatch.setattr(reads, "_fence", _no_fence)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.memory_key for h in out.results] == ["k"]
    assert out.coverage is not None and out.coverage.complete is False
    assert [(g.kind, g.reason, g.count) for g in out.coverage.gaps] == [("memory", "pending", 1)]
    assert [(q.namespace, q.agent, q.user_id) for q in scopes] == [("ns", "a", "*")]


async def test_the_two_legs_are_in_flight_together(monkeypatch: pytest.MonkeyPatch) -> None:
    """Each leg waits, inside its statement, until the other has started. Fails by the
    timeout when the legs run one after the other: the first then waits for a leg the
    search has not sent."""
    _one_key_held(monkeypatch, _Embedder(fails=False))
    started = {"value_distance": asyncio.Event(), "score": asyncio.Event()}
    in_flight: list[str] = []
    most = 0

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        nonlocal most
        in_flight.append(measure)
        most = max(most, len(in_flight))
        started[measure].set()
        await started["score" if measure == "value_distance" else "value_distance"].wait()
        in_flight.remove(measure)
        return [Candidate(KEY, "abc", 0.2 if measure == "value_distance" else 2.0)]

    monkeypatch.setattr(store, "candidates", _candidates)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    with degradations.unit():
        async with asyncio.timeout(1):
            out = await past_time.search_at(asked, INSTANTS)
    assert most == 2 and in_flight == []
    assert [h.memory_key for h in out.results] == ["k"]


async def test_a_private_row_under_the_shared_identity_is_no_shared_copy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A private row under the agent of the shared copies, with no user and no session,
    carries the identity a shared copy is ranked under. It is no candidate: the shared
    copies served are those of the shared set alone. Fails when the private candidate
    is taken for a shared copy: its key is then looked up among the shared set's, which
    does not hold it."""
    private = Candidate((*store.SHARED_IDENTITY, "k"), "sha-k", 0.1)
    copy = Candidate((*store.SHARED_IDENTITY, "other"), "", 0.3)
    shared = reads.SharedSet({"other": reads.SharedCopy("other", 300, "current", None)}, 100)
    asked: list[list[reads.SharedCopy]] = []

    async def _private_legs(*_a: Any) -> tuple[list[Candidate], list[Candidate]]:
        return [private], [private]

    async def _shared_legs(*_a: Any) -> tuple[list[Candidate], list[Candidate]]:
        return [copy], []

    async def _serve(
        _org: str, _ns: str, copies: list[reads.SharedCopy], _started_s: int, *, limit: int
    ) -> dict[str, reads.SharedServed]:
        asked.append(list(copies))
        return {}

    monkeypatch.setattr(past_time, "_legs", _private_legs)
    monkeypatch.setattr(past_time, "_shared_legs", _shared_legs)
    monkeypatch.setattr(reads, "serve_shared", _serve)
    search, _ = past_time._search_set(_input(), INSTANTS)
    ranked = await past_time._ranked(_input(), INSTANTS, search, shared, None, "m", 0)
    assert [c.key for c in ranked.fused] == [copy.key]
    assert await past_time._shared_hits(_input(), shared, ranked, 0) == (shared, [], 0)
    assert asked == [[shared.copies["other"]]]


async def test_search_projection_behind_503(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under the Postgres authority a search at another time waits until ClickHouse's
    history holds the namespace's committed revisions; past the wait it answers 503
    PROJECTION_BEHIND. Fails when the query is embedded or a leg is sent before the
    wait is met: the history then lacks the write of a moment ago."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation
    from server.memory.store import pg_memory

    embedder = _Embedder(fails=False)
    sent = _one_key_held(monkeypatch, embedder)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="when does it ship")
    waited: list[tuple[str, list[str], int, str]] = []

    async def _behind(org: str, namespaces: list[str], *, owed: int, parked: str) -> bool:
        waited.append((org, namespaces, owed, parked))
        raise ProjectionBehindError("the namespace's rows are not in ClickHouse yet")

    monkeypatch.setattr(pg_validation, "admit", _behind)
    with pytest.raises(ProjectionBehindError) as refused:
        await past_time.search_at(asked, INSTANTS)
    assert (refused.value.status_code, refused.value.code) == (503, "PROJECTION_BEHIND")
    # The same statement looks for a parked revision of any version, which the answer
    # would name: the history holds every version.
    assert waited == [("o", ["ns"], pg_memory.MEMORY_ROW, "history")]
    assert embedder.calls == 0 and sent == []


async def test_the_query_vector_is_none_when_the_embedder_fails_or_words_are_asked() -> None:
    """A failed embed leaves no query vector and notes the provider; `lexical` asks for
    the words leg alone, with no embed and nothing to note."""
    with degradations.unit():
        down = _Embedder(fails=True)
        assert await past_time._query_vector(_input(), down) is None
        assert down.calls >= 1
        noted = degradations.current()
        assert len(noted) == 1 and noted[0].startswith("embedder: words_leg_only")
    with degradations.unit():
        up = _Embedder(fails=False)
        assert await past_time._query_vector(_input(), up) == [0.5, 0.5]
        assert degradations.current() == []
        # `lexical` asks for the words leg alone: no embed and nothing to note.
        assert await past_time._query_vector(_input(search_mode="lexical"), up) is None
        assert up.calls == 1 and degradations.current() == []


def _as_of(**fields: Any) -> store.AsOfSet:
    search = SearchSet(
        query=ScopeQuery(org="o", namespace="n", agent="*", user_id="*", session_id="*"),
        served=fields.pop("served", ("active", "conflicted")),
        memory_type=None,
        excluded_types=("episodic",),
        tag_filter=fields.pop("tag_filter", None),
        run_id=None,
        session_ids=(),
        exclude_keys=(),
        **fields,
    )
    return store.as_of_set(
        search, 1_900_000_000_000_000_000, scope=WHOLE_NAMESPACE, since_s=0, margin_s=0
    )


def test_the_as_of_set_reads_the_history_alone_and_leaves_out_what_meaning_may_not_return() -> None:
    as_of = _as_of()
    sql = as_of.sql
    assert "FROM loom.memory_versions\n" in sql
    for table in ("loom.memory ", "loom.memory_embeddings", "loom.shared"):
        assert table not in sql, table
    # Deleted since, redacted or anonymized, `high` in any version, written by a
    # consolidation: none is in the set.
    for test in (
        "newest_delete < head_version",
        "anonymized_through < head_version",
        "NOT ever_high",
        "NOT ever_consolidated",
    ):
        assert test in sql, test
    assert as_of.params["k"] == 1_900_000_000_000_000_000
    # Each parameter the statement names is bound.
    import re

    named = set(re.findall(r"\{(\w+):", sql))
    assert named <= set(as_of.params), named - set(as_of.params)


@pytest.mark.parametrize("served", [("active", "conflicted"), None])
def test_the_as_of_set_reads_a_head_as_two_values_ordered_by_one_number(
    served: tuple[str, ...] | None,
) -> None:
    """Each key's head is read as its content hash and whether it passes the head test,
    in the order of one number. Fails when the statement reads a head column by column
    or orders the rows of a key by a pair again: either form costs every search a
    multiple of the statement's time."""
    sql = _as_of(served=served).sql
    assert sql.count("argMaxIf(") == 2, sql
    assert "AS head_sha" in sql and "AS head_passes" in sql
    assert "(head_differs OR head_passes)" in sql
    assert "(version, cityHash64(" not in sql and "(version, bitNot(" not in sql


def test_the_vector_leg_orders_todays_vectors_of_the_set_by_distance() -> None:
    as_of = _as_of()
    sql, params = store.vector_leg(as_of, "o", "n", "m", [0.1, 0.2], 60)
    assert "FROM loom.memory_embeddings AS e FINAL" in sql
    assert "ORDER BY value_distance ASC" in sql and "LIMIT {leg_limit:UInt32}" in sql
    assert as_of.by_hash() in sql and params["leg_limit"] == 60
    where = sql.split("WHERE", 1)[1]
    for live in ("e.tombstoned_at", "e.expires_at", "e.status", "e.valid_to"):
        assert live not in where.split(as_of.by_hash())[0], live


def test_the_words_leg_reads_the_text_of_the_versions_of_the_set() -> None:
    as_of = _as_of()
    sql, params = store.words_leg(as_of, "length(content_excerpt)", 60)
    assert "value_preview AS content_excerpt" in sql and "loom.memory_versions" in sql
    assert "loom.memory_embeddings" not in sql and "loom.memory " not in sql
    assert "score > 0" in sql and "ORDER BY score DESC" in sql
    assert params["k"] == as_of.params["k"] and params["leg_limit"] == 60


def test_the_words_leg_filters_its_score_one_level_above_the_alias() -> None:
    """The filter `score > 0` reads the column of the block below it. Fails when the
    alias and the filter share a level, the shape in which ClickHouse resolves a filter
    against the alias before a column of the same name."""
    from tests.unit.test_sql_alias_shadow import _split_subqueries, shadowed_aliases

    sql, _ = store.words_leg(_as_of(), "length(e.content_excerpt)", 60)
    assert shadowed_aliases(sql) == []
    outer, scored, *_ = _split_subqueries(sql)
    assert "AS score" not in outer and "WHERE score > 0" in outer
    assert "LIMIT 1 BY" in outer and "LIMIT {leg_limit:UInt32}" in outer
    assert "(length(e.content_excerpt)) AS score" in scored and "WHERE" not in scored


# ------------------------------------------------------------------ the per-key cap

VERSION = INSTANTS.record_ns - 1
OTHER = ("a", "-", "-", "other")


def _session_rows(dates: Sequence[datetime | None]) -> list[tuple[KeyId, MemoryRow]]:
    """One row of the key `k` a session, in rank order, each valid from its date. A row
    with no date carries the epoch an unset date reads as."""
    kept: list[tuple[KeyId, MemoryRow]] = []
    for n, valid_at in enumerate(dates, 1):
        cols: dict[str, Any] = {"session_id": f"s{n}", "valid_at": valid_at}
        if valid_at is None:
            cols["created_at"] = datetime(1970, 1, 1)
        kept.append((("a", "-", f"s{n}", "k"), _row(VERSION, **cols)))
    return kept


def _scores(kept: Sequence[tuple[KeyId, MemoryRow]]) -> dict[KeyId, float]:
    return {key: 1.0 / (60 + rank) for rank, (key, _) in enumerate(kept, 1)}


def _days(count: int) -> list[datetime | None]:
    return [NOW - timedelta(days=30 - day) for day in range(1, count + 1)]


def test_the_cap_keeps_a_keys_best_ranked_rows_and_seats_its_newest() -> None:
    """Five sessions wrote one key and rank oldest first, with another key's row fourth.
    The key keeps three rows: its two best-ranked, then its newest in the third's place
    with that place's score and the three components that say so. Fails when the rows
    the rule keeps are served in fused order alone: the key then holds five places."""
    kept = _session_rows(_days(5))
    kept.insert(3, (OTHER, _row(VERSION, memory_key="other")))
    scores = _scores(kept)
    s1, s2, s3, _other, _s4, s5 = (key for key, _ in kept)
    seats = past_time.seats("ns", kept, scores, 3)
    assert list(seats) == [s1, s2, s5, OTHER]
    assert seats[s5].rank_score == scores[s3]
    assert seats[s5].score_components == {
        "newest_of_key": 1.0,
        "newest_of_key_lift": scores[s3] - scores[s5],
        "rank_score": scores[s3],
    }
    for key in (s1, s2, OTHER):
        assert seats[key].rank_score == scores[key] and seats[key].score_components == {}


def test_a_cap_of_zero_keeps_every_row() -> None:
    kept = _session_rows(_days(5))
    seats = past_time.seats("ns", kept, _scores(kept), 0)
    assert list(seats) == [key for key, _ in kept]
    assert all(seat.score_components == {} for seat in seats.values())


def test_a_key_with_no_date_is_capped_by_rank_alone() -> None:
    """No row of the key carries a date, so none is its newest: the three best-ranked
    are kept, each with its own score."""
    kept = _session_rows([None] * 5)
    scores = _scores(kept)
    seats = past_time.seats("ns", kept, scores, 3)
    assert list(seats) == [key for key, _ in kept[:3]]
    assert all(seat.rank_score == scores[key] for key, seat in seats.items())
    assert all(seat.score_components == {} for seat in seats.values())


def _sessions_held(
    monkeypatch: pytest.MonkeyPatch, kept: Sequence[tuple[KeyId, MemoryRow]]
) -> list[tuple[KeyId, int]]:
    """A namespace whose history holds `kept`, which the vector leg returns in that
    order; each version read with its text is appended to the list returned."""
    _one_key_held(monkeypatch, _Embedder(fails=False))
    rows = dict(kept)
    read: list[tuple[KeyId, int]] = []

    async def _versions_at(*_a: Any, **_k: Any) -> dict[KeyId, list[MemoryRow]]:
        return {key: [row] for key, row in rows.items()}

    async def _bounds_and_heads(*_a: Any, **_k: Any) -> Any:
        return {key: _bounds(VERSION) for key in rows}, {key: _head(VERSION) for key in rows}, None

    async def _version_rows(
        _org: str, _ns: str, versions: Sequence[tuple[KeyId, int]], **_k: Any
    ) -> dict[tuple[KeyId, int], MemoryRow]:
        read.extend(versions)
        return {(key, version): rows[key] for key, version in versions}

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        if measure != "value_distance":
            return []
        return [Candidate(key, "abc", 0.1 * rank) for rank, key in enumerate(rows, 1)]

    monkeypatch.setattr(reads.store, "versions_at", _versions_at)
    monkeypatch.setattr(reads.store, "bounds_and_heads", _bounds_and_heads)
    monkeypatch.setattr(reads.store, "version_rows", _version_rows)
    monkeypatch.setattr(store, "candidates", _candidates)
    return read


async def test_a_row_the_cap_leaves_out_is_not_read_and_leaves_no_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five sessions wrote one key; another key ranks last. A search for three rows
    serves the key's two best-ranked rows and its newest in the third's place. The two
    rows the cap leaves out are not read with their text, get no receipt and are not in
    the exposure row; the other key, past `top_k`, is not either. The count is of the
    six candidates the rule kept. Fails when the cap is applied to the hits after the
    guards: every row of the key is then read with its text."""
    from server.memory.app import read_receipts
    from server.settings import settings

    kept = [*_session_rows(_days(5)), (OTHER, _row(VERSION, memory_key="other"))]
    s1, s2, _s3, _s4, s5, _other = (key for key, _ in kept)
    read = _sessions_held(monkeypatch, kept)
    receipts: list[str] = []
    exposed: list[str] = []
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    monkeypatch.setattr(read_receipts, "note_row", lambda row: receipts.append(row.session_id))
    monkeypatch.setattr(
        past_time, "_schedule_exposure", lambda _i, hits: exposed.extend(h.session_id for h in hits)
    )
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="where is it", top_k=3)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    served = ["s1", "s2", "s5"]
    assert [h.session_id for h in out.results] == served
    assert sorted(read) == sorted((key, VERSION) for key in (s1, s2, s5))
    assert receipts == served and exposed == served
    newest = out.results[2]
    assert newest.rank_score == pytest.approx(1 / 63)
    assert newest.score_components["newest_of_key"] == 1.0
    assert newest.score_components["rank_score"] == newest.rank_score
    assert newest.score_components["newest_of_key_lift"] == pytest.approx(1 / 63 - 1 / 65)
    assert [h.score_components for h in out.results[:2]] == [{}, {}]
    assert out.candidates_total == 6
    assert out.coverage is not None and out.coverage.complete is True


async def test_a_query_that_counts_is_served_every_row_of_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An aggregational query reads every row of a key, as it does with no time field."""
    from server.settings import settings

    _sessions_held(monkeypatch, _session_rows(_days(5)))
    monkeypatch.setattr(settings, "memory_search_per_key_cap", 3)
    asked = MemorySearchInput(
        org="o", namespace="ns", agent="a", query="how many cities did I visit", top_k=5
    )
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.session_id for h in out.results] == ["s1", "s2", "s3", "s4", "s5"]


async def test_the_guards_serve_what_the_chooser_names_and_count_what_the_rule_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The chooser is handed the candidates the rule kept, in rank order, each with the
    version judged. The guards serve the first `limit` of the keys it returns, in its
    order, read the text of those alone, and count every kept candidate."""
    kept = _session_rows(_days(4))
    read = _sessions_held(monkeypatch, kept)
    handed: list[tuple[KeyId, MemoryRow]] = []

    def choose(candidates: Sequence[tuple[KeyId, MemoryRow]]) -> list[KeyId]:
        handed.extend(candidates)
        return [key for key, _ in reversed(candidates)][:3]

    served = ("active", "conflicted")
    ranked = await reads.read_ranked(
        "o",
        "ns",
        INSTANTS,
        [(key, "abc") for key, _ in kept],
        limit=2,
        stated_dates_only=False,
        rule=reads.ReadRule(served, served, expiry_applies=True, ends_apply=True),
        matches=lambda _row: True,
        choose=choose,
    )
    assert handed == kept
    assert list(ranked.served) == [kept[3][0], kept[2][0]]
    assert sorted(read) == sorted((key, VERSION) for key in ranked.served)
    assert ranked.pool == 4


def _user_rows(users: Sequence[str]) -> list[tuple[KeyId, MemoryRow]]:
    """One key a user, `k1` upward in rank order."""
    return [
        (("a", user, "-", f"k{n}"), _row(VERSION, user_id=user, memory_key=f"k{n}"))
        for n, user in enumerate(users, 1)
    ]


def _guards_see(
    monkeypatch: pytest.MonkeyPatch,
    kept: Sequence[tuple[KeyId, MemoryRow]],
    *,
    erased: Sequence[str] = (),
    gone: Sequence[str] = (),
    whole: bool = False,
) -> list[list[str]]:
    """A namespace whose history holds `kept`, which the vector leg returns in that
    order, as the guards find it after the legs ran: the erasure ledger names the users
    in `erased`, and with `whole` the namespace; the versions of the keys in `gone` have
    left the history. The keys of each read of text are appended to the list returned,
    and `ledger` for each read of the ledger."""
    _sessions_held(monkeypatch, kept)
    rows = dict(kept)
    sent: list[list[str]] = []

    async def _version_rows(
        _org: str, _ns: str, versions: Sequence[tuple[KeyId, int]], **_k: Any
    ) -> dict[tuple[KeyId, int], MemoryRow]:
        sent.append([key[3] for key, _ in versions])
        return {(key, v): rows[key] for key, v in versions if key[3] not in gone}

    async def _ledger(_org: str, _ns: str, _since: int, _margin: int, probes: Any) -> Any:
        sent.append(["ledger"])
        reaching = [("user_id", user) for user in erased]
        return reaching + [("namespace", "ns")] * whole, [[] for _ in probes]

    monkeypatch.setattr(reads.store, "version_rows", _version_rows)
    monkeypatch.setattr(reads.store, "ledger_and_sizes", _ledger)
    return sent


@pytest.mark.parametrize("held", [{"erased": ["u1"]}, {"gone": ["k1"]}], ids=["fenced", "gone"])
async def test_a_chosen_row_the_guards_drop_gives_its_place_to_the_next_kept(
    monkeypatch: pytest.MonkeyPatch, held: dict[str, Any]
) -> None:
    """Three rows match a search for two. After the legs ranked them the guards drop the
    best-ranked: an erasure of its user reached the ledger, or its version left the
    history. The search answers the two others in rank order, counts the two, lists no
    gap and names the dropped key nowhere. Fails when the chosen rows are not replaced:
    the answer is then one hit, with no gap, while a third row matches."""
    sent = _guards_see(monkeypatch, _user_rows(["u1", "-", "-"]), **held)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="where is it", top_k=2)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.memory_key for h in out.results] == ["k2", "k3"]
    assert out.candidates_total == 2
    assert out.coverage is not None and out.coverage.complete is True
    assert _gaps(out) == []
    assert "k1" not in out.model_dump_json()
    assert sent == [["k1", "k2"], ["ledger"], ["k3"], ["ledger"]]


async def test_a_search_whose_chosen_rows_are_all_served_reads_the_guards_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three rows match a search for two and the guards drop none: one read of the text
    of the two chosen rows and one read of the ledger. Fails when the rows past `top_k`
    are read in case a chosen one is dropped."""
    sent = _guards_see(monkeypatch, _user_rows(["u1", "-", "-"]))
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="where is it", top_k=2)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert [h.memory_key for h in out.results] == ["k1", "k2"]
    assert out.candidates_total == 3
    assert sent == [["k1", "k2"], ["ledger"]]


async def _two_of(kept: Sequence[tuple[KeyId, MemoryRow]]) -> reads.RankedRead:
    """The guards over `kept`, every row a candidate, for a search that serves two."""
    served = ("active", "conflicted")
    return await reads.read_ranked(
        "o",
        "ns",
        INSTANTS,
        [(key, "abc") for key, _ in kept],
        limit=2,
        stated_dates_only=False,
        rule=reads.ReadRule(served, served, expiry_applies=True, ends_apply=True),
        matches=lambda _row: True,
    )


async def test_the_guards_are_read_once_more_over_at_most_limit_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five rows match a search for two and the versions of the first, the third and
    the fourth have left the history. The guards drop the first chosen row, then both
    rows of the one further read, which names the next two rows and no more: the fifth
    row is not read and the answer is one hit. The pool is the five less the three
    dropped. Fails when the search reads on until `top_k` rows are served: the
    statements of one request then grow with the rows the guards drop."""
    kept = _user_rows(["-"] * 5)
    sent = _guards_see(monkeypatch, kept, gone=["k1", "k3", "k4"])
    ranked = await _two_of(kept)
    assert [key[3] for key in ranked.served] == ["k2"]
    assert sent == [["k1", "k2"], ["ledger"], ["k3", "k4"], ["ledger"]]
    assert ranked.pool == 2


async def test_a_refill_passes_the_rows_the_fence_already_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Six rows match a search for two and an erasure reaches the user of the first,
    the third, the fourth and the fifth. The fence the first read found drops the first
    row; the further read names the sixth row alone, which takes the empty place, and
    reads no text of the user's other rows. Fails when the further read names the next
    two rows whoever wrote them: both are dropped and the answer is one hit."""
    kept = _user_rows(["u1", "-", "u1", "u1", "u1", "-"])
    sent = _guards_see(monkeypatch, kept, erased=["u1"])
    ranked = await _two_of(kept)
    assert [key[3] for key in ranked.served] == ["k2", "k6"]
    assert sent == [["k1", "k2"], ["ledger"], ["k6"], ["ledger"]]


async def test_a_further_read_whose_ledger_fails_fails_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The guards drop a chosen row and the ledger cannot be read after the text of the
    rows that would take its place: the request fails. Fails when the rows of the first
    read are answered alone, or the further rows are served under no fence."""
    kept = _user_rows(["u1", "-", "-"])
    sent = _guards_see(monkeypatch, kept, erased=["u1"])
    ledger = reads.store.ledger_and_sizes

    async def _down_after_the_first(*args: Any) -> Any:
        if ["ledger"] in sent:
            raise RuntimeError("ledger down")
        return await ledger(*args)

    monkeypatch.setattr(reads.store, "ledger_and_sizes", _down_after_the_first)
    with pytest.raises(RuntimeError, match="ledger down"):
        await _two_of(kept)
    assert sent == [["k1", "k2"], ["ledger"], ["k3"]]


async def test_a_namespace_under_erasure_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Three rows match a search for two while an erasure may reach the whole namespace.
    The guards drop both chosen rows and the third is not read: the fence that dropped
    them drops it too. Fails when the search reads the next rows: two statements that
    can serve nothing."""
    sent = _guards_see(monkeypatch, _user_rows(["u1", "-", "-"]), whole=True)
    asked = MemorySearchInput(org="o", namespace="ns", agent="a", query="where is it", top_k=2)
    with degradations.unit():
        out = await past_time.search_at(asked, INSTANTS)
    assert out.results == [] and _gaps(out) == []
    assert sent == [["k1", "k2"], ["ledger"]]


async def test_a_refill_serves_no_more_than_the_places_the_guards_emptied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Four rows match a search for two and the guards drop the first. The further read
    names the next two; the first of them takes the empty place and the other, which the
    guards keep too, is no hit and stays in the pool. Fails when every row of the
    further read is served: the answer then holds more than `top_k` rows."""
    kept = _user_rows(["u1", "-", "-", "-"])
    sent = _guards_see(monkeypatch, kept, erased=["u1"])
    ranked = await _two_of(kept)
    assert [key[3] for key in ranked.served] == ["k2", "k3"]
    assert sent == [["k1", "k2"], ["ledger"], ["k3", "k4"], ["ledger"]]
    assert ranked.pool == 3


def _copies_held(
    monkeypatch: pytest.MonkeyPatch,
    count: int,
    *,
    gone: Sequence[str] = (),
    erasure: bool = False,
    embedder: _Embedder | None = None,
    best: float = 1.0,
) -> list[list[tuple[str, int]]]:
    """A namespace that holds one private key and shares `count` copies, `s00` upward.
    The words leg returns the copies in that order from the score `best` down: below
    the private key, whose score is 2, unless `best` is above it. The history
    serves no row of the copies in `gone`: it no longer holds them, or a redaction
    scrubbed them. With `erasure` an unfinished erasure may reach the namespace. The
    pairs each read of the copies' text asks for are appended to the list returned."""
    from server.erasure.app import ledger_reads

    _one_key_held(monkeypatch, embedder or _Embedder(fails=False))
    copies = {
        name: reads.SharedCopy(name, 300, "current", None)
        for name in (f"s{n:02d}" for n in range(count))
    }
    asked: list[list[tuple[str, int]]] = []

    async def _shared_at(*_a: Any) -> reads.SharedSet:
        return reads.SharedSet(copies, oldest=100)

    async def _shared_candidates(
        sql: str, params: dict[str, Any], pairs: Any, measure: str
    ) -> list[Candidate]:
        if measure != "score":
            return []
        ranked = [
            Candidate((*store.SHARED_IDENTITY, name), "", best - rank / 1000)
            for rank, name in enumerate(copies)
        ]
        return ranked[: int(params["leg_limit"])]

    async def _rows(
        _org: str, _ns: str, pairs: Sequence[tuple[str, int]], limit: int | None = None
    ) -> dict[tuple[str, int], dict[str, Any]]:
        asked.append(list(pairs))
        row = {
            "value": '"the plan ships in May"',
            "memory_type": "semantic",
            "promoted_by": "human:pat",
            "promoted_from": ["o/ns/a/u1/-/k"],
        }
        return {pair: row for pair in [p for p in pairs if p[0] not in gone][:limit]}

    async def _erasures(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"scope_type": "user_id", "scope_value": "u9"}] if erasure else []

    monkeypatch.setattr(reads, "shared_at", _shared_at)
    monkeypatch.setattr(store, "shared_candidates", _shared_candidates)
    monkeypatch.setattr(reads.store, "shared_rows", _rows)
    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _erasures)
    monkeypatch.setattr(reads, "get_client", lambda: None)
    return asked


def _asked(**fields: Any) -> MemorySearchInput:
    return MemorySearchInput(
        org="o", namespace="ns", agent="a", query="when does it ship", **fields
    )


def _gaps(out: Any) -> list[tuple[str, str]]:
    return [(g.kind, g.reason) for g in out.coverage.gaps]


async def test_a_copy_the_history_no_longer_serves_gives_its_place_to_the_next_ranked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Five copies match and the history no longer serves the second. A search for three
    returns the first, the third and the fourth, reads the text of the ranked copies in
    one statement, and counts the four copies left. Fails when the first three ranked
    copies alone are read: the answer is then two hits, with no gap, while the fourth
    copy matches."""
    asked = _copies_held(monkeypatch, 5, gone=["s01"])
    with degradations.unit():
        out = await past_time.search_at(_asked(scope="shared", top_k=3), INSTANTS)
    assert [h.memory_key for h in out.results] == ["s00", "s02", "s03"]
    assert [[key for key, _ in pairs] for pairs in asked] == [["s00", "s01", "s02", "s03", "s04"]]
    assert out.candidates_total == 4
    assert out.coverage is not None and out.coverage.complete is True


async def test_candidates_total_counts_the_ranked_shared_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Thirty copies match a search for two: the pool is the thirty, beside the private
    key in the private scope, as the private candidates count the whole judged pool.
    Fails when the pool counts the shared hits, which `top_k` bounds."""
    _copies_held(monkeypatch, 30)
    with degradations.unit():
        alone = await past_time.search_at(_asked(scope="shared", top_k=2), INSTANTS)
        beside = await past_time.search_at(_asked(top_k=2), INSTANTS)
    assert [h.memory_key for h in alone.results] == ["s00", "s01"]
    assert alone.candidates_total == 30
    assert [h.memory_key for h in beside.results] == ["k", "s00"]
    assert beside.candidates_total == 31


async def test_cut_names_the_kind_whose_candidates_may_be_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The words leg over the shared copies returns as many as it may and the history
    serves three of the copies judged, so the answer is short of `top_k`: `cut` is a
    gap of the shared copies, and the private rows, whose legs returned one key, have
    none. Fails when one flag for every leg is listed on the memory."""
    gone = [f"s{n:02d}" for n in range(3, 60)]
    _copies_held(monkeypatch, 60, gone=gone)
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=10), INSTANTS)
    assert [h.memory_key for h in out.results] == ["k", "s00", "s01", "s02"]
    assert _gaps(out) == [("shared", "cut")]


async def test_an_embedder_that_fails_cuts_each_kind_it_ranks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the embedder failing no vector leg ran, over the private rows or over the
    shared copies: `cut` is a gap of both."""
    _copies_held(monkeypatch, 2, embedder=_Embedder(fails=True))
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=10), INSTANTS)
    assert [h.memory_key for h in out.results] == ["k", "s00", "s01"]
    assert _gaps(out) == [("memory", "cut"), ("shared", "cut")]


@pytest.mark.parametrize("scope", ["private", "shared"])
async def test_a_fenced_namespace_answers_as_one_that_shares_nothing(
    monkeypatch: pytest.MonkeyPatch, scope: str
) -> None:
    """While an erasure may reach the namespace no shared copy is a hit, and the answer
    is that of a namespace that shares nothing: no gap and no copy in the pool, although
    the words leg over the copies was full and copies stayed unjudged. Fails when the
    full leg is listed as `cut`, or the unjudged copies are counted: either tells the
    caller that copies matched."""
    _copies_held(monkeypatch, 60, erasure=True)
    with degradations.unit():
        out = await past_time.search_at(_asked(scope=scope, top_k=10), INSTANTS)
    private = scope == "private"
    assert [h.memory_key for h in out.results] == (["k"] if private else [])
    assert _gaps(out) == [] and out.coverage.complete is True
    assert out.candidates_total == (1 if private else 0)
    assert [(k.kind, k.retained_from) for k in out.coverage.kinds if k.kind == "shared"] == [
        ("shared", None)
    ]


@pytest.mark.parametrize(
    ("held", "hits", "gaps", "pool"),
    [
        ({}, [f"s{n:02d}" for n in range(10)], [], 41),
        ({"erasure": True}, ["k"], [], 1),
        ({"gone": [f"s{n:02d}" for n in range(40)]}, ["k"], [("shared", "cut")], 11),
    ],
    ids=["served", "fenced", "gone"],
)
async def test_a_shared_copy_takes_no_judged_place_from_a_private_row(
    monkeypatch: pytest.MonkeyPatch,
    held: dict[str, Any],
    hits: list[str],
    gaps: list[tuple[str, str]],
    pool: int,
) -> None:
    """Forty copies outrank the one private key in a search by words for ten. Each kind
    is judged to its own reach, so the private key is judged behind them: the copies
    are the hits when the history serves them, and the private key is the hit when an
    erasure fences the copies or the history no longer serves them. Fenced, the answer
    lists no gap and counts the private key alone. Fails when one reach bounds both kinds:
    the copies fill it, the private key is never judged, and the answer is empty with
    `cut` listed on the memory."""
    _copies_held(monkeypatch, 40, best=3.0, **held)
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=10, search_mode="lexical"), INSTANTS)
    assert [h.memory_key for h in out.results] == hits
    assert _gaps(out) == gaps
    assert out.candidates_total == pool


async def test_an_unjudged_copy_that_outranks_the_hit_is_a_cut_of_the_shared_copies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Forty copies outrank the one private key in a search by words for one, and the
    history no longer serves the 21 copies judged. The private key fills `top_k`, so
    the answer is not short, but the 22nd copy outranks it and was never judged: `cut`
    is a gap of the shared copies. Fails when `cut` is listed for a short answer alone:
    the block then reads complete while a copy that should be the hit is left out."""
    _copies_held(monkeypatch, 40, best=3.0, gone=[f"s{n:02d}" for n in range(21)])
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=1, search_mode="lexical"), INSTANTS)
    assert [h.memory_key for h in out.results] == ["k"]
    assert _gaps(out) == [("shared", "cut")]
    assert out.candidates_total == 20


async def test_an_unjudged_private_row_that_outranks_the_hit_is_a_cut_of_the_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Twenty-one private candidates the history does not hold outrank the private key
    in a search by words for one, and two copies rank below it. The guards turn the 21
    judged candidates down and a copy fills `top_k`, but the private key outranks it
    and was never judged: `cut` is a gap of the memory. Fails when `cut` is listed for
    a short answer alone."""
    _copies_held(monkeypatch, 2)
    unheld = [Candidate(("a", "-", "-", f"p{n:02d}"), "abc", 5.0 - n / 1000) for n in range(21)]

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        return [*unheld, Candidate(KEY, "abc", 2.0)]

    monkeypatch.setattr(store, "candidates", _candidates)
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=1, search_mode="lexical"), INSTANTS)
    assert [h.memory_key for h in out.results] == ["s00"]
    assert _gaps(out) == [("memory", "cut")]


async def test_a_row_past_a_full_legs_limit_that_may_reach_the_hit_is_a_cut_of_the_memory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """About a world time every candidate is judged. The words leg over the private
    rows returns as many candidates as it may, the guards turn each one down, and a
    copy that ranks below them fills `top_k`. A private row past the leg's limit may
    outrank the copy: `cut` is a gap of the memory. Fails when `cut` is listed for a
    short answer and for an unjudged candidate alone."""
    from server.core.past_time import Instants

    about = Instants(clock="world", record_ns=INSTANTS.record_ns, world=NOW - timedelta(days=90))
    _copies_held(monkeypatch, 1)
    asked = _asked(top_k=1, search_mode="lexical")
    limit = past_time._leg_limit(asked, about)
    unheld = [Candidate(("a", "-", "-", f"p{n:03d}"), "abc", 5.0 - n / 1000) for n in range(limit)]

    async def _candidates(sql: str, params: dict[str, Any], measure: str) -> list[Candidate]:
        return unheld

    monkeypatch.setattr(store, "candidates", _candidates)
    with degradations.unit():
        out = await past_time.search_at(asked, about)
    assert [h.memory_key for h in out.results] == ["s00"]
    assert ("memory", "cut") in _gaps(out) and ("shared", "cut") not in _gaps(out)


async def test_a_private_answer_that_fills_top_k_above_its_unjudged_rows_is_not_cut(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sixty private rows match a search for three, as many as a leg returns: 23 are
    judged, the three best are the hits, and the unjudged rows and a row past the leg's
    limit rank below them, so no gap is listed."""
    kept = [
        (("a", "-", f"s{n:02d}", f"key-{n:02d}"), _row(VERSION, memory_key=f"key-{n:02d}"))
        for n in range(60)
    ]
    _sessions_held(monkeypatch, kept)
    with degradations.unit():
        out = await past_time.search_at(_asked(top_k=3), INSTANTS)
    assert [h.memory_key for h in out.results] == ["key-00", "key-01", "key-02"]
    assert _gaps(out) == [] and out.candidates_total == 60


@pytest.mark.parametrize(
    ("unseen", "score", "cuts"),
    [
        # A candidate past a full leg's limit can score what the last hit scores.
        ((0.5, None), 0.5, (True, False)),
        ((None, 0.5), 0.5, (False, True)),
        # The last hit outranks every candidate past the limit.
        ((0.5, 0.5), 0.51, (False, False)),
        ((None, None), 0.1, (False, False)),
    ],
)
def test_a_candidate_past_a_full_legs_limit_that_may_reach_the_hit_is_a_cut_of_its_kind(
    unseen: tuple[float | None, float | None], score: float, cuts: tuple[bool, bool]
) -> None:
    ranked = past_time._Ranked([], [], unseen_private=unseen[0], unseen_shared=unseen[1])
    hit = past_time._MemorySearchHit.model_construct(rank_score=score)
    assert past_time._cuts(ranked, [hit], 1, False) == cuts


async def test_a_full_leg_or_an_unjudged_candidate_is_of_its_own_kind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A leg that returned as many candidates as it may, and a candidate past the
    judged reach, mark the kind they are of: the private rows or the shared copies. A
    full leg's mark is the most a candidate past its limit scores from that leg: the
    term of the rank after the kind's last candidate."""
    names = [f"s{n:02d}" for n in range(60)]
    shared = reads.SharedSet({n: reads.SharedCopy(n, 300, "current", None) for n in names}, 100)
    copies = [
        Candidate((*store.SHARED_IDENTITY, n), "", 0.5 - i / 1000) for i, n in enumerate(names)
    ]
    rows = [Candidate(("a", "-", "-", f"p{n:02d}"), "sha", 2.0 - n / 1000) for n in range(60)]
    below = [replace(c, measure=c.measure - 1.9) for c in rows]
    found: dict[str, list[Candidate]] = {}

    async def _private_legs(*_a: Any) -> tuple[list[Candidate], list[Candidate]]:
        return found.get("vector", []), found["private"]

    async def _shared_legs(*_a: Any) -> tuple[list[Candidate], list[Candidate]]:
        return found.get("shared_vector", []), found["shared"]

    monkeypatch.setattr(past_time, "_legs", _private_legs)
    monkeypatch.setattr(past_time, "_shared_legs", _shared_legs)
    search, _ = past_time._search_set(_asked(), INSTANTS)

    prose = _asked(top_k=5)

    async def ranked(
        private: list[Candidate], copies: list[Candidate], asked: MemorySearchInput = prose
    ) -> past_time._Ranked:
        found.update(private=private, shared=copies)
        return await past_time._ranked(asked, INSTANTS, search, shared, None, "m", 0)

    async def full(private: list[Candidate], copies: list[Candidate]) -> tuple[bool, bool]:
        out = await ranked(private, copies)
        return (
            out.unseen_private is not None or bool(out.unjudged(shared=False)),
            out.unseen_shared is not None or bool(out.unjudged(shared=True)),
        )

    assert await full(rows[:3], copies[:3]) == (False, False)
    # 25 candidates of each kind are judged, whichever kind ranks first.
    assert await full(rows[:20], copies[:20]) == (False, False)
    assert await full(below[:40], copies[:3]) == (True, False)
    assert await full(rows[:40], copies[:3]) == (True, False)
    assert await full(rows[:3], copies[:40]) == (False, True)
    # A leg that is full, with every candidate of the other kind judged.
    assert await full(below, copies[:3]) == (True, False)
    assert await full(rows[:3], copies) == (False, True)
    assert await full(rows, copies) == (True, True)
    # Only a leg that is full sets what a candidate past its limit may score. The
    # words leg ranks the rows 1 to 60 and the copies after them.
    w_lex = past_time._rrf_lexical_weight(past_time._words_query(prose, "m"))
    out = await ranked(rows[:40], copies)
    assert (out.unseen_private, out.unseen_shared) == (None, w_lex / (60 + 101))
    out = await ranked(rows, copies)
    assert (out.unseen_private, out.unseen_shared) == (w_lex / (60 + 61), w_lex / (60 + 121))
    # A private row under the shared identity is no candidate: it fills the leg and
    # sets no score, whatever copy has its key.
    stray = Candidate((*store.SHARED_IDENTITY, "s59"), "sha", 0.0)
    out = await ranked([*rows[:59], stray], copies)
    assert out.unseen_private == w_lex / (60 + 60)
    # Both legs over the private rows are full and the copies rank first in each: 60
    # copies in the vector leg, which is full, and three in the words leg. Each term
    # carries its leg's weight, and the better one is kept: the words leg's for prose,
    # the vector leg's for a query shaped like code, whose words weigh less.
    found.update(vector=rows, shared_vector=[replace(c, measure=c.measure - 1) for c in copies])
    code = prose.model_copy(update={"query": "server/memory/app/past_time.py"})
    w_code = past_time._rrf_lexical_weight(past_time._words_query(code, "m"))
    assert w_code < 0.5 < w_lex == 1.0
    out = await ranked(below, copies[:3])
    assert (out.unseen_private, out.unseen_shared) == (1.0 / (60 + 64), 1.0 / (60 + 61))
    out = await ranked(below, copies[:3], code)
    assert (out.unseen_private, out.unseen_shared) == (1.0 / (60 + 121), 1.0 / (60 + 61))


def test_the_as_of_set_tests_every_tag_and_the_excluded_ones_on_the_head() -> None:
    from server.core.tag_sql import TagFilter

    as_of = _as_of(tag_filter=TagFilter(("a", "b"), "exact_all", ("wip",)))
    assert (
        "(hasAll(tags, {tags:Array(String)}) AND NOT hasAny(tags, {exclude_tags:Array(String)}))"
        in as_of.sql
    )
    assert as_of.params["tags"] == ["a", "b"] and as_of.params["exclude_tags"] == ["wip"]
    assert "tags" not in _as_of().params


def test_a_search_at_another_time_reads_the_hard_tag_filter_of_its_request() -> None:
    from server.core.tag_sql import TagFilter

    def tags_of(**fields: Any) -> TagFilter | None:
        search, _ = past_time._search_set(_input(**fields), INSTANTS)
        return search.tag_filter

    assert tags_of() is None
    assert tags_of(tags=["a", "b"], tags_every=True, exclude_tags=["wip"]) == TagFilter(
        ("a", "b"), "exact_all", ("wip",)
    )
    assert tags_of(tags=["a"], tags_soft=True, exclude_tags=["wip"]) == TagFilter(
        (), "exact_any", ("wip",)
    )
    search, _ = past_time._search_set(_input(tags=["a", "b"], exclude_tags=["wip"]), INSTANTS)
    matches = past_time._matches(search)
    assert matches(_row(1, tags=["a"]))
    assert not matches(_row(1, tags=["a", "wip"]))
    assert not matches(_row(1, tags=["c"]))
    every, _ = past_time._search_set(_input(tags=["a", "b"], tags_every=True), INSTANTS)
    assert past_time._matches(every)(_row(1, tags=["b", "a"]))
    assert not past_time._matches(every)(_row(1, tags=["a"]))


async def test_a_shared_copy_carries_no_tag_so_an_exclusion_keeps_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = reads.SharedSet({"s": reads.SharedCopy("s", 300, "current", None)}, oldest=100)

    async def _shared_at(*_a: Any) -> reads.SharedSet:
        return held

    monkeypatch.setattr(reads, "shared_at", _shared_at)

    async def shared(**fields: Any) -> reads.SharedSet:
        input = _input(**fields)
        search, _ = past_time._search_set(input, INSTANTS)
        return await past_time._shared_set(input, search, INSTANTS)

    assert await shared(exclude_tags=["wip"]) is held
    assert await shared(tags=["a"], tags_soft=True) is held
    assert not (await shared(tags=["a"])).copies
    assert not (await shared(tags=["a"], exclude_tags=["wip"])).copies
