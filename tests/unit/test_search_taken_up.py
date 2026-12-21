"""`memory.search` with `namespace_scope: taken_up`, through the real handler: the
vector leg, the take-up helper and the head read are faked. The home results are those of
scope `this`, and `taken_up_results` holds at most three hits of at most three taken-up
namespaces, each read once."""

from __future__ import annotations

import asyncio
import hashlib
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.api.models_search import MemorySearchInput
from server.memory.app.search import date_window, taken_up
from server.memory.domain import fact_scope, served_label
from server.memory.domain.search_types import SearchHit
from server.memory.store.rows import IdentityKey
from server.observability import degradations
from tests.unit.memory_search_fakes import install_search_fakes

HOME = "ns"
ADA = "human:ada@example.com"


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _leg_hit(
    key: str, sim: float, *, agent: str | None = "a", text: str | None = None, version: int = 1
) -> SearchHit:
    """A hit of the dense leg; `text` is the body its vector was built from."""
    return SearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"fact about {key}",
        distance=1.0 - sim,
        rank_score=sim,
        version=version,
        identity=(agent, "-", "-") if agent else None,
        content_sha256=_sha(text) if text else "",
    )


def _head(text: str, *, actor: str = ADA, version: int = 1, **more: Any) -> dict[str, Any]:
    """The current row of a key, as the head read answers it."""
    return {
        "version": version,
        "status": "active",
        "actor": actor,
        "sensitivity": "",
        "content_sha256": _sha(text),
        "tombstoned_at": None,
        "redacted_at": None,
        "expires_at": None,
        "valid_to": None,
        **more,
    }


def _id(ns: str, key: str, agent: str = "a") -> IdentityKey:
    return ("o", ns, agent, "-", "-", key)


class _World:
    """The home namespace with two rows, and what the fakes answer and record."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.env = install_search_fakes(monkeypatch)
        # A home hit names no row: the pass would read its head, which no fake holds.
        self.env.hits_by_ns[HOME] = [
            _leg_hit("home-1", 0.9, agent=None, text="h1"),
            _leg_hit("home-2", 0.8, agent=None, text="h2"),
        ]
        self.taken: list[str] = []
        self.take_up_reads = 0
        self.heads: dict[IdentityKey, dict[str, Any]] = {}
        self.head_reads: list[list[IdentityKey]] = []

        async def _taken_up(org: str, home: str) -> list[str]:
            self.take_up_reads += 1
            return list(self.taken)

        async def _heads(keys: Any) -> dict[IdentityKey, dict[str, Any]]:
            self.head_reads.append(list(keys))
            return {k: v for k, v in self.heads.items() if k in set(keys)}

        monkeypatch.setattr(
            "server.identity.app.namespace_membership.taken_up_memory_namespaces", _taken_up
        )
        monkeypatch.setattr(taken_up, "guidance_heads", _heads)

    def namespace(self, ns: str, *hits: tuple[str, float], text: str | None = None) -> None:
        """A taken-up namespace whose leg answers `hits`, each the current row of its key."""
        self.taken.append(ns)
        self.env.hits_by_ns[ns] = [
            _leg_hit(key, sim, text=text or f"{ns}/{key}") for key, sim in hits
        ]
        for key, _ in hits:
            self.heads[_id(ns, key)] = _head(text or f"{ns}/{key}")

    def queries(self, ns: str) -> list[Any]:
        return [q for q in self.env.search_queries if q.namespace == ns]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    return _World(monkeypatch)


async def _search(scope: str = "taken_up", **more: Any) -> Any:
    from server.memory.app.search import handle_memory_search

    base: dict[str, Any] = {
        "org": "o",
        "namespace": HOME,
        "agent": "a",
        "query": "what is my favorite color",
        "namespace_scope": scope,
        "top_k": 5,
        "auto_touch": False,
    }
    degradations.begin()
    return await handle_memory_search(MemorySearchInput(**{**base, **more}))


def _short_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """A budget a stuck read ends soon, with the row read's share of it."""
    monkeypatch.setattr(taken_up, "BUDGET_S", 0.1)
    monkeypatch.setattr(taken_up, "ROW_READ_RESERVE_S", 0.05)


def _home(out: Any) -> list[tuple[str, str, float]]:
    """The home answer a taken-up read must leave as it is."""
    return [(r.namespace, r.memory_key, round(r.rank_score, 9)) for r in out.results]


def _keys(out: Any) -> list[tuple[str, str]]:
    return [(h.namespace, h.memory_key) for h in out.taken_up_results]


async def test_at_most_three_namespaces_and_three_hits(world: _World) -> None:
    """Fails when a namespace is asked for more than three rows or read by another leg
    than the dense one, when more than three hits are answered or in another order than
    similarity, or when the home results differ from those of scope `this`."""
    world.namespace("t1", ("a", 0.70), ("b", 0.60), ("c", 0.50))
    world.namespace("t2", ("d", 0.75), ("e", 0.65))
    world.namespace("t3", ("f", 0.72))
    this = await _search("this")
    assert this.taken_up_results == [] and world.take_up_reads == 0
    # scope `this` reads its own namespace and no row of another
    assert [q.namespace for q in world.env.search_queries] == [HOME] and world.head_reads == []
    assert "taken_up_namespaces" not in this.retrieval_work
    assert [r.memory_key for r in this.results] == ["home-1", "home-2"]

    out = await _search()
    assert _keys(out) == [("t2", "d"), ("t3", "f"), ("t1", "a")]
    assert [h.author for h in out.taken_up_results] == [ADA] * 3
    assert all(h.score_components == {"foreign": 1.0} for h in out.taken_up_results)
    assert _home(out) == _home(this)
    assert (out.abstain, out.retrieval_risk, out.candidates_total) == (
        this.abstain,
        this.retrieval_risk,
        this.candidates_total,
    )
    assert out.namespaces_searched == [HOME, "t1", "t2", "t3"]
    assert out.namespaces_skipped == []
    assert out.retrieval_work["taken_up_namespaces"] == 3
    assert out.retrieval_work["vector_queries"] == this.retrieval_work["vector_queries"] + 3
    for ns in ("t1", "t2", "t3"):
        [q] = world.queries(ns)
        assert (q.top_k, q.search_mode, q.include_top_n_unmatched) == (3, "semantic", 0)
        assert q.execution_planes == ["fact"]
    # no hit of `results` carries the writer's key on the wire, every taken-up hit does
    wire = out.model_dump()
    assert all("author" not in h for h in wire["results"])
    assert [h["author"] for h in wire["taken_up_results"]] == [ADA] * 3


async def test_the_widening_flags_do_not_reach_a_taken_up_namespace(world: _World) -> None:
    """Fails when `include_proposed`, `include_superseded` or `include_duplicates` of the
    request widens the read of a taken-up namespace, or a hit whose current row is a
    proposal, a superseded row or a duplicate is answered under them."""
    world.namespace("t1", ("accepted", 0.9), ("proposal", 0.8), ("retired", 0.7), ("copy", 0.6))
    world.heads[_id("t1", "proposal")]["status"] = "proposed"
    world.heads[_id("t1", "retired")]["status"] = "superseded"
    world.heads[_id("t1", "copy")]["status"] = "duplicate"
    out = await _search(include_proposed=True, include_superseded=True, include_duplicates=True)
    [home, *_] = world.queries(HOME)
    assert (home.include_proposed, home.include_superseded, home.include_duplicates) == (
        True,
        True,
        True,
    )
    [q] = world.queries("t1")
    assert (q.include_proposed, q.include_superseded, q.include_duplicates) == (
        False,
        False,
        False,
    )
    assert _keys(out) == [("t1", "accepted")]


async def test_four_taken_up_namespaces_name_the_fourth(world: _World) -> None:
    """Fails when a fourth taken-up namespace is read, or is not named as skipped."""
    for ns in ("t1", "t2", "t3", "t4"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    out = await _search()
    assert out.namespaces_skipped == ["t4"]
    assert out.namespaces_searched == [HOME, "t1", "t2", "t3"]
    assert world.queries("t4") == []
    assert all(ns != "t4" for ns, _ in _keys(out))


async def test_a_weak_hit_is_not_shown(world: _World) -> None:
    """Fails when a namespace whose own verdict abstains still answers a hit, or when a
    hit under the threshold of a namespace that answers is shown."""
    world.namespace("weak", ("w1", 0.10), ("w2", 0.05))
    world.namespace("mixed", ("strong", 0.80), ("tail", 0.10))
    out = await _search()
    assert _keys(out) == [("mixed", "strong")]
    # a namespace that abstained was still read
    assert out.namespaces_searched == [HOME, "weak", "mixed"]


async def test_a_narrowed_token_gets_none(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a token bounded to one user or session is served another namespace's
    rows, or the take-up read is made for it."""
    world.namespace("t1", ("a", 0.9))
    monkeypatch.setattr(taken_up, "request_narrowed", lambda: True)
    out = await _search()
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.take_up_reads == 0 and world.queries("t1") == []


async def test_a_narrowed_read_scope_gets_none(world: _World) -> None:
    """Fails when a request that narrows itself below the namespace is served the
    taken-up namespaces' rows."""
    world.namespace("t1", ("a", 0.9))
    out = await _search(read_scope="own_user", user_id="u1")
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.take_up_reads == 0 and world.queries("t1") == []


async def test_a_promoted_scope_read_gets_none(world: _World) -> None:
    """Fails when a request for promoted rows starts the read: a promoted row's head is
    not the one a taken-up hit is judged by, so every read would answer nothing."""
    from server.memory.app.search import handle_memory_search

    world.namespace("t1", ("a", 0.9))
    out = await handle_memory_search(
        MemorySearchInput(
            org="o",
            namespace=HOME,
            agent="a",
            query="q",
            namespace_scope="taken_up",
            scope="shared",
            auto_touch=False,
        )
    )
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.take_up_reads == 0 and world.queries("t1") == []


async def test_a_merged_pass_and_a_page_request_get_none(world: _World) -> None:
    """Fails when a pass its parent merges, or a request for a parked page, starts the
    read: the parent serves the first, and the parked list is the home pool's."""
    from server.memory.app.search import handle_memory_search

    world.namespace("t1", ("a", 0.9))
    merged = MemorySearchInput(
        org="o", namespace=HOME, agent="a", query="q", namespace_scope="taken_up", auto_touch=False
    )
    merged._merged_into_parent = True
    out = await handle_memory_search(merged)
    assert out.taken_up_results == [] and world.take_up_reads == 0

    paged = MemorySearchInput(
        org="o", namespace=HOME, query="q", namespace_scope="taken_up", page="p1"
    )
    out = await handle_memory_search(paged)
    assert out.taken_up_results == [] and world.take_up_reads == 0
    assert world.queries("t1") == [] and world.head_reads == []


async def test_taken_up_under_an_all_mine_default_is_settled_to_all_mine(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a deployment whose default reads every namespace of the caller serves
    a `taken_up` request less than its default, or when the value is rewritten on a
    deployment whose default is `this`."""
    from server.memory.app.search.request import _resolve_search_input
    from server.settings import settings

    asked = MemorySearchInput(org="o", namespace=HOME, query="q", namespace_scope="taken_up")
    settled, *_ = await _resolve_search_input(asked)
    assert settled.namespace_scope == "taken_up"
    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", "all_mine")
    settled, *_ = await _resolve_search_input(asked)
    assert settled.namespace_scope == "all_mine"
    unset, *_ = await _resolve_search_input(asked.model_copy(update={"namespace_scope": None}))
    assert unset.namespace_scope == "all_mine"


@pytest.mark.parametrize(
    ("default", "settled", "reason"),
    [
        ("this", True, "scope_ceiling"),
        ("this", False, "scope_ceiling"),
        ("all_mine", True, "fanout_limit"),
        ("all_mine", False, "fanout_limit"),
    ],
)
def test_the_memory_leg_names_the_limit_of_the_scope_the_search_read(
    monkeypatch: pytest.MonkeyPatch, default: str, settled: bool, reason: str
) -> None:
    """A `taken_up` request read as `all_mine` names the fan-out's limit for the
    namespaces it left unread, not the scope ceiling; fails when the reason follows the
    scope the request sent. A parked page (no settled input) settles the request's."""
    from server.memory.api.models_search import MemorySearchOutput
    from server.memory.app.search import handler
    from server.memory.app.search.request import _settle_scope
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", default)
    asked = MemorySearchInput(org="o", namespace=HOME, query="q", namespace_scope="taken_up")
    out = MemorySearchOutput(results=[], embedding_model="m", namespaces_skipped=["ops"])
    if settled:
        out._settled_input = _settle_scope(asked)
    (leg,) = handler._coverage(asked, out).legs
    assert (leg.state, leg.reason, leg.namespaces) == ("partial", reason, ["ops"])


async def test_a_hit_names_the_writer_of_its_own_row(world: _World) -> None:
    """Fails when a hit is labelled with the writer of another row under its key, when a
    row with no recorded writer names one, or when a hit whose leg read no row identity,
    so that its row cannot be read, is answered."""
    world.namespace("t1", ("by-ada", 0.9), ("by-bob", 0.8), ("unsigned", 0.7), ("unnamed", 0.6))
    world.env.hits_by_ns["t1"][1] = _leg_hit("by-bob", 0.8, agent="b", text="t1/by-bob")
    world.heads[_id("t1", "by-bob", "b")] = _head("t1/by-bob", actor="human:bob@example.com")
    world.heads[_id("t1", "unsigned")]["actor"] = ""
    world.env.hits_by_ns["t1"][3] = _leg_hit("unnamed", 0.6, agent=None, text="t1/unnamed")
    out = await _search()
    assert [(h.memory_key, h.author) for h in out.taken_up_results] == [
        ("by-ada", ADA),
        ("by-bob", "human:bob@example.com"),
        ("unsigned", ""),
    ]


async def test_a_copy_among_taken_up_hits_is_dropped(world: _World) -> None:
    """Fails when the same text is answered twice (from two taken-up namespaces, or
    from one of them and the home results), when a hit whose vector row holds no hash is
    treated as a copy, or when the head read asks for the rows of the home hits."""
    world.namespace("t1", ("guide", 0.70), text="same text")
    world.namespace("t2", ("guide-copy", 0.90), text="same text")
    world.namespace("t3", ("home-copy", 0.95), ("unhashed-1", 0.60), ("unhashed-2", 0.55))
    # the body of the home hit `home-1`
    world.env.hits_by_ns["t3"][0] = _leg_hit("home-copy", 0.95, text="h1")
    world.heads[_id("t3", "home-copy")] = _head("h1")
    for n, key in ((1, "unhashed-1"), (2, "unhashed-2")):
        world.env.hits_by_ns["t3"][n] = _leg_hit(key, 0.65 - n / 20)
    out = await _search()
    assert _keys(out) == [("t2", "guide-copy"), ("t3", "unhashed-1"), ("t3", "unhashed-2")]
    # one read, by identity, of the rows of the taken-up hits alone
    [keys] = world.head_reads
    assert sorted(keys) == sorted(
        _id(ns, key)
        for ns, key in (
            ("t1", "guide"),
            ("t2", "guide-copy"),
            ("t3", "home-copy"),
            ("t3", "unhashed-1"),
            ("t3", "unhashed-2"),
        )
    )


async def test_a_high_sensitivity_row_and_a_hit_with_no_live_row_are_dropped(
    world: _World,
) -> None:
    """Fails when a hit whose row is graded high, is tombstoned or expired, or whose row
    the read did not return, is answered."""
    world.namespace("t1", ("secret", 0.9), ("gone", 0.8), ("plain", 0.7))
    world.namespace("t2", ("deleted", 0.6), ("expired", 0.5))
    world.heads[_id("t1", "secret")]["sensitivity"] = "high"
    del world.heads[_id("t1", "gone")]
    world.heads[_id("t2", "deleted")]["tombstoned_at"] = "2001-01-01 00:00:00"
    world.heads[_id("t2", "expired")]["expires_at"] = "2001-01-01 00:00:00"
    out = await _search()
    assert _keys(out) == [("t1", "plain")]


async def test_a_window_keeps_the_taken_up_hits_its_heads_date_inside_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken-up hit is answered without the date check, whose copy's write
    time is no date of its row: a row first written before `since` and revised after it
    is outside the window. One date read is made beside the head read, none without a
    window, and a failed one answers no taken-up hit."""
    world.namespace("t1", ("said-inside", 0.9), ("revised-inside", 0.8), ("written-inside", 0.7))
    dates = {
        _id("t1", "said-inside"): (datetime(2026, 11, 4), datetime(2026, 11, 12)),
        _id("t1", "revised-inside"): (None, datetime(2026, 10, 1)),
        _id("t1", "written-inside"): (None, datetime(2026, 11, 5)),
    }
    reads: list[list[IdentityKey]] = []

    async def _dates(keys: Any) -> dict[IdentityKey, tuple[datetime | None, datetime]]:
        reads.append(list(keys))
        return {k: dates[k] for k in keys if k in dates}

    monkeypatch.setattr(date_window, "row_dates", _dates)
    since = datetime(2026, 11, 2, tzinfo=UTC)
    out = await _search(since=since)
    assert _keys(out) == [("t1", "said-inside"), ("t1", "written-inside")]
    assert reads == world.head_reads
    reads.clear()
    assert len(_keys(await _search())) == 3 and reads == []

    async def _fails(keys: Any) -> Any:
        raise RuntimeError("the authority did not answer")

    monkeypatch.setattr(date_window, "row_dates", _fails)
    out = await _search(since=since)
    assert out.taken_up_results == []
    noted = "memory.search: taken_up_rows_unread"
    assert any(n.startswith(noted) for n in degradations.current())


async def test_a_hit_whose_current_row_is_not_the_one_it_read_is_dropped(world: _World) -> None:
    """Fails when a taken-up hit is answered with the excerpt of a row that was since
    redacted, rejected, retired or rewritten: its vector row lags the row, and every
    other served hit is judged by its current row."""
    world.namespace(
        "t1", ("redacted", 0.95), ("rejected", 0.9), ("retired", 0.85), ("current", 0.5)
    )
    world.namespace("t2", ("rewritten", 0.8), ("new-body", 0.75), ("touched", 0.4))
    world.heads[_id("t1", "redacted")]["redacted_at"] = "2001-01-01 00:00:00"
    world.heads[_id("t1", "rejected")]["status"] = "rejected"
    world.heads[_id("t1", "retired")]["status"] = "superseded"
    # another revision holding another body, and the same revision holding another body
    world.heads[_id("t2", "rewritten")] = _head("the row as rewritten", version=2)
    world.heads[_id("t2", "new-body")] = _head("another body")
    # another revision of the body the hit read is the row as served
    world.heads[_id("t2", "touched")]["version"] = 3
    out = await _search()
    assert _keys(out) == [("t1", "current"), ("t2", "touched")]
    assert out.namespaces_searched == [HOME, "t1", "t2"]


async def test_a_stale_hit_is_dropped_under_the_postgres_authority(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken-up hit the Postgres authority no longer serves is answered."""
    from server.memory.app.search import pg_validation

    world.namespace("t1", ("current", 0.9), ("replaced", 0.8))
    judged: list[tuple[str, list[str]]] = []

    async def _stale(org: str, namespace: str, hits: list[Any]) -> list[bool]:
        judged.append((namespace, [h.memory_key for h in hits]))
        return [h.memory_key == "replaced" for h in hits]

    monkeypatch.setattr(pg_validation, "stale_flags", _stale)
    out = await _search()
    assert judged == [("t1", ["current", "replaced"])]
    assert _keys(out) == [("t1", "current")]


async def test_a_hit_the_repository_instruction_file_carries_gives_its_place(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken-up memory that an instruction file of the request's repository
    already carries is answered, takes one of the three places, or goes uncounted."""
    from server.memory.app import instruction_hide
    from server.memory.domain.request_repo import set_request_client, set_request_repo
    from server.memory.store.instructions import RefRow

    world.namespace("t1", ("stated", 0.9), ("b", 0.8), ("c", 0.7), ("d", 0.6))
    ref = RefRow(
        namespace="t1",
        memory_id="00000000-0000-4000-8000-000000000001",
        agent="a",
        memory_key="stated",
        content_sha8=_sha("t1/stated")[:8],
        loaded_by=("claude-code", "codex"),
    )

    async def _has_refs(org: str, **_: Any) -> bool:
        return True

    async def _refs(org: str, repo_id: str, **_: Any) -> dict[Any, RefRow]:
        return {ref.key: ref}

    monkeypatch.setattr(instruction_hide.store, "org_has_refs", _has_refs)
    monkeypatch.setattr(instruction_hide.store, "refs_for_repo", _refs)
    assert [key for _, key in _keys(await _search())] == ["stated", "b", "c"]
    set_request_repo("repo:0123456789")
    set_request_client("claude-code")
    out = await _search()
    assert _keys(out) == [("t1", "b"), ("t1", "c"), ("t1", "d")]
    assert out.retrieval_work["in_instruction_file_dropped"] == 1


async def test_search_items_and_search_keys_include_the_taken_up_hits(world: _World) -> None:
    """Fails when a taken-up hit is not receipted or recorded as served, or is recorded
    under the home namespace, or when a search with `auto_touch` false records a served
    row."""
    from server.memory.app import read_receipts, served_reads

    world.namespace("t1", ("a", 0.9))
    out = await _search()
    asked = SimpleNamespace(namespace=HOME, auto_touch=True)
    items = read_receipts.search_items(asked, out)
    assert [(i.namespace, i.key, i.version) for i in items] == [
        (HOME, "home-1", 1),
        (HOME, "home-2", 1),
        ("t1", "a", 1),
    ]
    assert served_reads.search_keys(asked, out) == [
        (HOME, "home-1"),
        (HOME, "home-2"),
        ("t1", "a"),
    ]
    assert served_reads.search_keys(SimpleNamespace(namespace=HOME, auto_touch=False), out) == []
    # memory.ask shares the extractor, and its answer has no such list
    ask = SimpleNamespace(results=out.results)
    assert len(read_receipts.search_items(asked, ask)) == 2


# --- round trips: what one namespace's read sends, and in which order ---------------


def _dense_row(ns: str, key: str) -> dict[str, Any]:
    """The row the dense read of `ns` answers for `key`, the current row of that key."""
    return {
        "memory_key": key,
        "memory_type": "semantic",
        "content_excerpt": f"fact about {key}",
        "distance": 0.1,
        "rank_score": 0.9,
        "version": 1,
        "content_sha256": _sha(f"{ns}/{key}"),
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
    }


class _Statements:
    """A ClickHouse client that answers the dense read with `rows` and keeps every
    statement it was sent."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.sent: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        self.sent.append(sql)
        return list(self.rows) if "FROM loom.memory_embeddings AS e" in sql else []


async def test_a_taken_up_namespace_is_read_in_one_statement(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of a taken-up namespace sends a statement after its dense
    read: its rows are ranked by cosine alone, so the reinforcement counts of their keys
    are not read."""
    import server.memory.app.retrieval as retrieval
    from server.memory.app.retrieval.search import vector_search
    from server.settings import settings

    # the probe of the namespace's key reuse is cached, and is not this read's statement
    monkeypatch.setattr(settings, "memory_search_key_axis", "off")
    # nor is the patch-part probe a codes-first fact read sends first: the read is exact
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    world.namespace("t1", ("a", 0.9))
    ch = _Statements([_dense_row("t1", "a")])
    faked = retrieval.vector_search

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        # the real leg for the taken-up namespace, the faked one for the home namespace
        return await vector_search(q, ch=ch) if q.namespace == "t1" else await faked(q)

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    out = await _search()
    assert _keys(out) == [("t1", "a")]
    assert len(ch.sent) == 1 and "FROM loom.memory_embeddings AS e" in ch.sent[0]


async def test_the_calibration_of_a_taken_up_namespace_is_read_beside_its_dense_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the calibration of a taken-up namespace is read after its dense read
    answered, instead of while it runs."""
    import server.memory.app.embedder_calibration as ec
    import server.memory.app.retrieval as retrieval

    world.namespace("t1", ("a", 0.9))
    faked = retrieval.vector_search
    calibration_asked = asyncio.Event()

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        if q.namespace == "t1":  # answers once the calibration read was sent
            await calibration_asked.wait()
        return await faked(q)

    async def _calibration(org: str, ns: str) -> None:
        if ns == "t1":
            calibration_asked.set()

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    monkeypatch.setattr(ec, "resolve_calibration", _calibration)
    _short_budget(monkeypatch)
    out = await _search()
    assert _keys(out) == [("t1", "a")]
    assert out.namespaces_searched == [HOME, "t1"]


async def test_a_failed_dense_read_cancels_the_calibration_read_of_its_namespace(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the calibration read of a taken-up namespace outlives the failure of
    that namespace's dense read."""
    import server.memory.app.embedder_calibration as ec
    import server.memory.app.retrieval as retrieval

    world.namespace("t1", ("a", 0.9))
    faked = retrieval.vector_search
    calibration_asked = asyncio.Event()
    cancelled: list[str] = []

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        if q.namespace == "t1":  # fails once the calibration read was sent
            await calibration_asked.wait()
            raise RuntimeError("the dense read failed")
        return await faked(q)

    async def _calibration(org: str, ns: str) -> None:
        if ns != "t1":
            return
        calibration_asked.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(ns)
            raise

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    monkeypatch.setattr(ec, "resolve_calibration", _calibration)
    out = await _search()
    assert cancelled == ["t1"]
    assert out.taken_up_results == []
    assert "memory.search: taken_up_namespace_dropped (t1)" in degradations.current()


async def test_a_recency_weight_and_a_hard_tag_add_no_statement_to_a_taken_up_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the request's recency weight reaches the read of a taken-up namespace:
    with a recency cue it re-ranks the rows by age, and with a hard tag it sends a second
    statement for the newest rows."""
    import server.memory.app.retrieval as retrieval
    from server.memory.app.retrieval.search import vector_search
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_key_axis", "off")
    # nor is the patch-part probe a codes-first fact read sends first: the read is exact
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    world.namespace("t1", ("a", 0.9))
    ch = _Statements([_dense_row("t1", "a")])
    faked = retrieval.vector_search
    asked: list[Any] = []

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        if q.namespace != "t1":
            return await faked(q)
        asked.append(q)
        return await vector_search(q, ch=ch)

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    out = await _search(query="what is the latest finding", tags=["x"], recency_pool_weight=0.5)
    [q] = asked
    # the request carries what sends the second statement: a cue, a hard tag and a weight
    assert q.recency_intent and q.tags == ["x"] and not q.tags_soft
    assert {h.recency_pool_weight for h in world.queries(HOME)} == {0.5}
    assert q.recency_pool_weight == 0.0
    assert len(ch.sent) == 1 and "FROM loom.memory_embeddings AS e" in ch.sent[0]
    assert _keys(out) == [("t1", "a")]


class _StuckProbe:
    """A ClickHouse client whose key-reuse probe of `stuck` never answers. Every other
    probe answers no reuse, and a dense read answers one row of its namespace."""

    def __init__(self, stuck: str) -> None:
        self.stuck = stuck
        self.probed: list[str] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[dict]:
        ns = (params or {})["ns"]
        if "AS reused_share" in sql:
            self.probed.append(ns)
            if ns == self.stuck:
                await asyncio.Event().wait()
            return [{"reused_share": 0.0}]
        return [_dense_row(ns, f"{ns}-key")] if "FROM loom.memory_embeddings AS e" in sql else []


async def test_a_namespace_whose_key_axis_probe_never_answers_is_dropped_alone(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the key-axis probe of one taken-up namespace, which its own read
    sends, holds the reads of the others: the namespace is dropped and named, and the
    other two answer."""
    import server.memory.app.retrieval as retrieval
    from server.memory.app.retrieval.search import vector_search
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_key_axis", "auto")
    for ns in ("t1", "t2", "t3"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    ch = _StuckProbe("t2")
    faked = retrieval.vector_search

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        # the real leg, which probes its namespace, for the taken-up namespaces
        return await faked(q) if q.namespace == HOME else await vector_search(q, ch=ch)

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    _short_budget(monkeypatch)
    out = await _search()
    assert sorted(ch.probed) == ["t1", "t2", "t3"]
    assert _keys(out) == [("t1", "t1-key"), ("t3", "t3-key")]
    assert out.namespaces_searched == [HOME, "t1", "t3"]
    assert "memory.search: taken_up_namespace_dropped (t2)" in degradations.current()


# --- the early start and the one deadline -------------------------------------------


async def test_the_taken_up_namespaces_are_read_beside_the_home_legs(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of a taken-up namespace starts after the home leg answered,
    so that the home answer waits for the whole of it."""
    import server.memory.app.retrieval as retrieval

    world.namespace("t1", ("a", 0.9))
    faked = retrieval.vector_search
    asked = asyncio.Event()

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        if q.namespace == "t1":
            asked.set()
        else:  # the home leg answers once the taken-up namespace's read was sent
            await asyncio.wait_for(asked.wait(), 1.0)
        return await faked(q)

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    out = await _search()
    assert [q.namespace for q in world.env.search_queries] == ["t1", HOME]
    assert _keys(out) == [("t1", "a")]


async def test_a_note_of_a_taken_up_read_is_not_one_of_the_home_pool(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a note a taken-up namespace's read makes while the home pool is built
    is parked with that pool's pages, or is missing from the answer's `degraded`."""
    import server.memory.app.retrieval as retrieval

    world.namespace("t1", ("a", 0.9))
    faked = retrieval.vector_search
    noted = "clickhouse: vector_leg_empty (of t1)"

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        if q.namespace == "t1":
            degradations.partial("clickhouse", "vector_leg_empty", "of t1")
        return await faked(q)

    pool_notes: list[str] = []
    finish = taken_up.finish

    async def _finish(ctx: Any, output: Any) -> None:
        pool_notes.extend(ctx.pool_degraded)
        assert noted not in degradations.current()
        await finish(ctx, output)

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    monkeypatch.setattr(taken_up, "finish", _finish)
    out = await _search()
    assert _keys(out) == [("t1", "a")]
    assert noted not in pool_notes
    assert noted in degradations.current()


class _Deadline:
    """A search on a clock that moves only while every task waits: when `finish` was
    entered and left, and when the stuck reads were cancelled."""

    def __init__(self, world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
        import server.memory.app.retrieval as retrieval

        self.loop = asyncio.get_running_loop()
        self.stuck_namespaces: set[str] = set()
        self.rows_stuck = False
        self.cancelled: dict[str, float] = {}
        self.entered = self.left = 0.0
        self.waits: list[float] = []
        answer, finish, heads = retrieval.vector_search, taken_up.finish, taken_up.guidance_heads

        async def _leg(q: Any, *, ch: Any = None) -> list[SearchHit]:
            await self._stick(q.namespace, q.namespace in self.stuck_namespaces)
            return await answer(q, ch=ch)

        async def _heads(keys: Any) -> Any:
            await self._stick("rows", self.rows_stuck)
            return await heads(keys)

        async def _finish(ctx: Any, output: Any) -> None:
            self.entered = self.loop.time()
            await finish(ctx, output)
            self.left = self.loop.time()
            self.waits.append(self.left - self.entered)

        monkeypatch.setattr(retrieval, "vector_search", _leg)
        monkeypatch.setattr(taken_up, "guidance_heads", _heads)
        monkeypatch.setattr(taken_up, "finish", _finish)

    async def _stick(self, name: str, stuck: bool) -> None:
        if not stuck:
            return
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            self.cancelled[name] = self.loop.time() - self.entered
            raise

    async def search(self) -> Any:
        from tests.unit.clock_fake import ManualClock, idle_time

        with idle_time(self.loop, ManualClock(t=self.loop.time())):
            return await _search()


@pytest.mark.asyncio(loop_scope="function")
async def test_one_deadline_bounds_the_namespace_reads_and_the_row_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a slow namespace read and a slow row read together hold the home
    answer longer than the budget, when a namespace is cut at another time than the
    row read's share before that end, or when a row read that starts early is cut
    before the end of the budget."""
    for ns in ("t1", "t2"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    this = await _search("this")
    run = _Deadline(world, monkeypatch)
    budget, reserve = taken_up.BUDGET_S, taken_up.ROW_READ_RESERVE_S

    run.stuck_namespaces, run.rows_stuck = {"t2"}, True
    out = await run.search()
    assert _home(out) == _home(this) and out.taken_up_results == []
    assert out.namespaces_searched == [HOME, "t1"]
    assert run.cancelled == pytest.approx({"t2": budget - reserve, "rows": budget})
    assert run.left - run.entered == pytest.approx(budget)
    notes = degradations.current()
    assert "memory.search: taken_up_namespace_dropped (t2)" in notes
    assert any(n.startswith("memory.search: taken_up_rows_unread") for n in notes)

    # every namespace answered before the home answer was built: the row read has it all
    run.stuck_namespaces, run.cancelled = set(), {}
    out = await run.search()
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME, "t1", "t2"]
    assert run.cancelled == pytest.approx({"rows": budget})
    assert run.left - run.entered == pytest.approx(budget)

    # and a row read that answers leaves the home answer waiting for nothing
    run.rows_stuck, run.cancelled = False, {}
    out = await run.search()
    assert _keys(out) == [("t1", "t1-key"), ("t2", "t2-key")]
    assert run.cancelled == {} and run.left == run.entered


@pytest.mark.asyncio(loop_scope="function")
async def test_a_take_up_read_with_no_answer_at_the_cut_answers_none(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the read of which namespaces were taken up holds the home answer past
    the namespaces' share of the budget, or ends unnamed."""
    world.namespace("t1", ("a", 0.9))
    this = await _search("this")

    async def _unanswered(org: str, home: str) -> list[str]:
        await asyncio.Event().wait()
        return []

    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", _unanswered
    )
    run = _Deadline(world, monkeypatch)
    out = await run.search()
    assert _home(out) == _home(this)
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.queries("t1") == []
    assert run.left - run.entered == pytest.approx(taken_up.BUDGET_S - taken_up.ROW_READ_RESERVE_S)
    assert any(n.startswith("memory.search: taken_up_unread") for n in degradations.current())


@pytest.mark.asyncio(loop_scope="function")
async def test_a_resolved_list_is_read_with_no_take_up_read_inside_its_bound(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search inside `resolved` makes a take-up read of its own, reads
    another list than the one handed over, loses its cut at three namespaces, or holds
    the home answer longer than the share of the budget the caller's bound gives; and
    when a search outside it reads anything but its own take-up."""
    for ns in ("t1", "t2", "t3", "t4"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    handed = list(world.taken)
    world.taken = ["elsewhere"]  # what a take-up read of the search's own would answer
    run = _Deadline(world, monkeypatch)
    run.stuck_namespaces = {"t2"}
    with taken_up.resolved(handed, seconds=0.1):
        out = await run.search()
    assert world.take_up_reads == 0
    assert out.namespaces_searched == [HOME, "t1", "t3"] and out.namespaces_skipped == ["t4"]
    assert _keys(out) == [("t1", "t1-key"), ("t3", "t3-key")]
    cut_at = (taken_up.BUDGET_S - taken_up.ROW_READ_RESERVE_S) * 0.1 / taken_up.BOUND_S
    assert run.cancelled == pytest.approx({"t2": cut_at})
    assert run.left - run.entered == pytest.approx(cut_at)

    run.stuck_namespaces = set()
    out = await run.search()
    assert world.take_up_reads == 1 and out.namespaces_searched == [HOME, "elsewhere"]


@pytest.mark.asyncio(loop_scope="function")
async def test_a_due_answer_is_held_half_of_the_time_left_to_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search inside `resolved` with a `due` time holds its home answer for
    the taken-up hits longer than the share of the budget that half of the time left to
    `due` gives, or holds it at all once `due` has passed."""
    from tests.unit.clock_fake import ManualClock, idle_time

    world.namespace("t1", ("t1-key", 0.9))
    run = _Deadline(world, monkeypatch)
    run.stuck_namespaces = {"t1"}
    share = (taken_up.BUDGET_S - taken_up.ROW_READ_RESERVE_S) / taken_up.BOUND_S

    # `due` is read on the clock the search runs on, which the home read does not move.
    with idle_time(run.loop, ManualClock(t=run.loop.time())):
        with taken_up.resolved(["t1"], seconds=taken_up.BOUND_S, due=run.loop.time() + 0.06):
            out = await _search()
        assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
        assert run.cancelled == pytest.approx({"t1": share * 0.03})

        with taken_up.resolved(["t1"], seconds=taken_up.BOUND_S, due=run.loop.time() - 1.0):
            await _search()
    assert run.waits == pytest.approx([share * 0.03, 0.0])


# --- one taken-up read for a request whose home pool is read again -----------------


@pytest.mark.asyncio(loop_scope="function")
async def test_an_empty_home_pool_reads_the_taken_up_namespaces_once(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the re-read of an empty home pool starts a second take-up read or a
    second read of a taken-up namespace, or when the home answer waits for the taken-up
    part more than once."""
    world.env.hits_by_ns[HOME] = []
    for ns in ("t1", "t2"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    run = _Deadline(world, monkeypatch)
    run.rows_stuck = True
    out = await run.search()
    assert out.results == [] and out.taken_up_results == []
    assert len(world.queries(HOME)) == 2  # the home pool was read again
    assert world.take_up_reads == 1
    assert [len(world.queries(ns)) for ns in ("t1", "t2")] == [1, 1]
    # the re-read pass joins no taken-up read: the one wait is the first pass's
    assert sum(run.waits) == pytest.approx(taken_up.BUDGET_S)

    run.rows_stuck = False
    out = await run.search()
    assert out.results == [] and _keys(out) == [("t1", "t1-key"), ("t2", "t2-key")]
    assert out.namespaces_searched == [HOME, "t1", "t2"]


async def test_an_adopted_reread_carries_the_hits_of_the_one_taken_up_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the answer of a re-read that found the home rows the first pass missed
    comes without the taken-up hits, or when the taken-up namespaces are read twice for
    it."""
    import server.memory.app.retrieval as retrieval

    world.namespace("t1", ("a", 0.9))
    faked = retrieval.vector_search
    home_reads = 0

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        nonlocal home_reads
        hits = await faked(q)
        if q.namespace != HOME:
            return hits
        home_reads += 1
        return [] if home_reads == 1 else hits  # the first read lands on a lagging replica

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    out = await _search()
    assert [r.memory_key for r in out.results] == ["home-1", "home-2"]
    assert out.retrieval_work["read_your_writes_retry"] is True
    assert _keys(out) == [("t1", "a")]
    assert out.namespaces_searched == [HOME, "t1"]
    assert out.retrieval_work["taken_up_namespaces"] == 1
    assert world.take_up_reads == 1 and len(world.queries("t1")) == 1


# --- the deployment's default scope changes while a request runs --------------------


def _fan_out(monkeypatch: pytest.MonkeyPatch, *namespaces: str) -> list[str]:
    """The caller's fan-out is `namespaces`. Returns the orgs it was resolved for, one
    for each pass that read as `all_mine`."""
    from server.auth.fanout import Fanout

    resolved: list[str] = []

    async def _fanout(org: str, cap: int | None = None, kinds: str | None = None) -> Fanout:
        resolved.append(org)
        return Fanout(org=org, namespaces=namespaces, cap=32)

    monkeypatch.setattr("server.memory.app.search.scope.resolve_fanout", _fanout)
    return resolved


def _default_turns(monkeypatch: pytest.MonkeyPatch, later: str) -> None:
    """The deployment's default scope becomes `later` at the first read of a namespace:
    after the request settled its scope, and before a pass re-enters."""
    import server.memory.app.retrieval as retrieval
    from server.settings import settings

    faked = retrieval.vector_search

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        monkeypatch.setattr(settings, "memory_search_default_namespace_scope", later)
        return await faked(q)

    monkeypatch.setattr(retrieval, "vector_search", _leg)


@pytest.mark.parametrize(
    ("asked", "first", "later", "settled_as"),
    [
        ("taken_up", "this", "all_mine", "taken_up"),
        ("taken_up", "all_mine", "this", "all_mine"),
        (None, "this", "all_mine", "this"),
        (None, "all_mine", "this", "all_mine"),
    ],
)
async def test_a_pass_that_re_enters_keeps_the_scope_the_request_settled(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
    asked: str | None,
    first: str,
    later: str,
    settled_as: str,
) -> None:
    """Fails when a pass that re-enters with the settled request (the re-read of a
    namespace written a moment ago, the re-read of the home pool, the iterative retry)
    reads the deployment default a second time and settles another scope than the first
    pass did."""
    from server.memory.app.search.request import _resolve_search_input
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", first)
    sent = MemorySearchInput(org="o", namespace=HOME, query="q", namespace_scope=asked)
    settled, *_ = await _resolve_search_input(sent)
    assert settled.namespace_scope == settled_as
    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", later)
    for re_entered in (
        settled,
        settled.model_copy(update={"_pass_depth": 1}),
        settled.model_copy(update={"_pass_depth": 1, "_merged_into_parent": True}),
    ):
        again, *_ = await _resolve_search_input(re_entered)
        assert again.namespace_scope == settled_as
    # A request sent after the change settles on the new default.
    fresh, *_ = await _resolve_search_input(sent)
    assert fresh.namespace_scope == ("all_mine" if later == "all_mine" else asked or "this")


async def test_a_default_that_turns_all_mine_mid_request_answers_one_taken_up_search(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the re-read of an empty home pool reads the deployment default again:
    it then reads every namespace of the caller, as `all_mine` does, beside the taken-up
    read of the first pass, and the answer names the taken-up namespace twice."""
    from server.memory.app.search import guidance

    world.env.hits_by_ns[HOME] = []
    world.namespace("t1", ("a", 0.9))
    # A home pass that read `t1` would serve its row: it reads the heads `world` holds.
    monkeypatch.setattr(guidance, "guidance_heads", taken_up.guidance_heads)
    fanned = _fan_out(monkeypatch, HOME, "t1")
    _default_turns(monkeypatch, "all_mine")
    out = await _search()
    assert len(world.queries(HOME)) == 2  # the home pool was read again
    assert out.namespaces_searched == [HOME, "t1"]
    assert out.results == [] and _keys(out) == [("t1", "a")]
    assert out.retrieval_work["taken_up_namespaces"] == 1
    # the home legs read the home namespace alone: the one read of `t1` is the taken-up one
    assert fanned == [] and len(world.queries("t1")) == 1


async def test_a_default_that_turns_this_mid_request_answers_one_all_mine_search(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the re-read of a request settled as `all_mine` reads the home
    namespace alone once the default is `this`: with no taken-up read either, that is
    less than each of the two scopes answers."""
    import server.memory.app.retrieval as retrieval
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_search_default_namespace_scope", "all_mine")
    world.taken.append("t1")
    world.env.hits_by_ns["t1"] = [_leg_hit("t1-key", 0.85, agent=None, text="t1")]
    fanned = _fan_out(monkeypatch, HOME, "t1")
    faked = retrieval.vector_search
    reads: dict[str, int] = {}

    async def _leg(q: Any, **kw: Any) -> list[SearchHit]:
        reads[q.namespace] = reads.get(q.namespace, 0) + 1
        hits = await faked(q)
        return [] if reads[q.namespace] == 1 else hits  # the first pass: a lagging replica

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    _default_turns(monkeypatch, "this")
    out = await _search()
    assert out.retrieval_work["read_your_writes_retry"] is True
    assert reads == {HOME: 2, "t1": 2} and len(fanned) == 2  # each pass read both namespaces
    assert sorted(r.memory_key for r in out.results) == ["home-1", "home-2", "t1-key"]
    assert out.namespaces_searched == [HOME, "t1"]
    assert out.taken_up_results == [] and world.take_up_reads == 0
    assert "taken_up_namespaces" not in out.retrieval_work


async def test_a_joined_answer_names_a_namespace_once(world: _World) -> None:
    """Fails when `namespaces_searched` repeats a namespace that the home read and the
    taken-up read both searched, or moves a namespace from the place it was read in."""

    async def _ended() -> None:
        return None

    read = taken_up._Read(
        work={"vector_queries": 2}, read=["t1", "t2"], answers={"t1": [], "t2": []}
    )
    read.task = asyncio.ensure_future(_ended())
    await read.task
    asked = MemorySearchInput(org="o", namespace=HOME, query="q", namespace_scope="taken_up")
    out = SimpleNamespace(
        results=[], namespaces_searched=[HOME, "t2"], namespaces_skipped=[], retrieval_work={}
    )
    degradations.begin()
    await taken_up.finish(SimpleNamespace(taken_up=read, input=asked), out)
    assert out.namespaces_searched == [HOME, "t2", "t1"]
    assert out.retrieval_work["taken_up_namespaces"] == 2


# --- chaos: each fails when the search raises or `results` change -------------------


async def test_one_failing_namespace_is_dropped_and_reported(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one namespace's failed read fails the search, takes the other
    namespaces' hits with it, or is not named in `degraded`."""
    import server.memory.app.retrieval as retrieval

    for ns in ("t1", "t2", "t3"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    this = await _search("this")
    answer = retrieval.vector_search

    async def _failing(q: Any, *, ch: Any = None) -> list[SearchHit]:
        if q.namespace == "t2":
            raise RuntimeError("the read of t2 failed")
        return await answer(q, ch=ch)

    monkeypatch.setattr(retrieval, "vector_search", _failing)
    out = await _search()
    assert _home(out) == _home(this)
    assert _keys(out) == [("t1", "t1-key"), ("t3", "t3-key")]
    assert out.namespaces_searched == [HOME, "t1", "t3"]
    assert out.namespaces_skipped == []
    assert out.retrieval_work["taken_up_namespaces"] == 2
    assert "memory.search: taken_up_namespace_dropped (t2)" in degradations.current()


async def test_a_namespace_with_no_answer_at_the_cut_is_dropped(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a namespace whose read has not answered holds the search past the
    budget, or when the budget and the row read's share of it are not the documented
    ones: 250 ms, which leaves room under 300 ms, and its last 100 ms."""
    import server.memory.app.retrieval as retrieval

    assert (taken_up.BUDGET_S, taken_up.ROW_READ_RESERVE_S) == (0.25, 0.1)
    for ns in ("t1", "t2"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    this = await _search("this")
    answer = retrieval.vector_search
    never = asyncio.Event()

    async def _stuck(q: Any, *, ch: Any = None) -> list[SearchHit]:
        if q.namespace == "t2":
            await never.wait()
        return await answer(q, ch=ch)

    monkeypatch.setattr(retrieval, "vector_search", _stuck)
    _short_budget(monkeypatch)
    out = await _search()
    assert _home(out) == _home(this)
    assert _keys(out) == [("t1", "t1-key")]
    assert out.namespaces_searched == [HOME, "t1"]
    assert "memory.search: taken_up_namespace_dropped (t2)" in degradations.current()


async def test_a_failed_take_up_read_answers_none_and_degrades(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed take-up read fails the search, or reads any other namespace
    instead of answering no taken-up hit."""
    world.namespace("t1", ("a", 0.9))
    this = await _search("this")

    async def _unread(org: str, home: str) -> list[str]:
        raise RuntimeError("grants unread")

    monkeypatch.setattr(
        "server.identity.app.namespace_membership.taken_up_memory_namespaces", _unread
    )
    out = await _search()
    assert _home(out) == _home(this)
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.queries("t1") == []
    assert any(n.startswith("memory.search: taken_up_unread") for n in degradations.current())


async def test_a_failed_row_read_answers_none_and_degrades(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a failed or slow row read fails the search or still answers a hit:
    without its row a hit's sensitivity is not known."""
    world.namespace("t1", ("a", 0.9))
    this = await _search("this")

    async def _unread(keys: Any) -> dict:
        raise RuntimeError("rows unread")

    monkeypatch.setattr(taken_up, "guidance_heads", _unread)
    out = await _search()
    assert _home(out) == _home(this)
    assert out.taken_up_results == []
    assert out.namespaces_searched == [HOME, "t1"]
    noted = "memory.search: taken_up_rows_unread"
    assert any(n.startswith(noted) for n in degradations.current())

    never = asyncio.Event()

    async def _slow(keys: Any) -> dict:
        await never.wait()
        return {}

    monkeypatch.setattr(taken_up, "guidance_heads", _slow)
    _short_budget(monkeypatch)
    out = await _search()
    assert _home(out) == _home(this) and out.taken_up_results == []
    assert any(n.startswith(noted) for n in degradations.current())


# ---------------------------------------------------------------------------
# What the reads cost beside the home search.
# ---------------------------------------------------------------------------


def _ceiling_world(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Four taken-up namespaces under a ceiling of 1000 vector rows: `t2` is kept past
    it and `t3` at it."""
    from server.memory.app import scan_ceiling
    from server.settings import settings

    monkeypatch.setattr(settings, "search_scope_ceiling_rows", 1000)
    for ns in ("t1", "t2", "t3", "t4"):
        world.namespace(ns, (f"{ns}-key", 0.9))
    scan_ceiling._keep(("o", "t2"), 1001)
    scan_ceiling._keep(("o", "t3"), 1000)


async def test_a_taken_up_namespace_past_the_scope_ceiling_is_named_and_not_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search that reads its namespaces whole reads a taken-up namespace
    whose kept count is past `search_scope_ceiling_rows`, leaves it out without its name
    in `namespaces_skipped`, or gives its place to the fourth namespace; and when one at
    the ceiling is left out."""
    _ceiling_world(world, monkeypatch)
    this = await _search("this", agent="*")
    out = await _search(agent="*")
    assert _home(out) == _home(this)
    assert world.queries("t2") == [] and world.queries("t4") == []
    assert _keys(out) == [("t1", "t1-key"), ("t3", "t3-key")]
    assert out.namespaces_searched == [HOME, "t1", "t3"]
    assert out.namespaces_skipped == ["t2", "t4"]
    assert out.retrieval_work["taken_up_namespaces"] == 2
    # A bound, as the third-namespace cut: no read failed, so `degraded` names nothing.
    assert [n for n in degradations.current() if "taken_up" in n] == []


@pytest.mark.parametrize(
    "narrowed", [{"agent": "a"}, {"agent": "*", "user_id": "u"}, {"agent": "*", "session_id": "s"}]
)
async def test_a_narrowed_search_reads_a_taken_up_namespace_past_the_scope_ceiling(
    world: _World, monkeypatch: pytest.MonkeyPatch, narrowed: dict[str, str]
) -> None:
    """Fails when a search narrowed by agent, user or session, which reads a slice of a
    namespace by the sort key, leaves a taken-up namespace past
    `search_scope_ceiling_rows` unread: the same search is served when it addresses that
    namespace by name."""
    _ceiling_world(world, monkeypatch)
    out = await _search(**narrowed)
    assert [q.namespace for ns in ("t1", "t2", "t3", "t4") for q in world.queries(ns)] == [
        "t1",
        "t2",
        "t3",
    ]
    assert out.namespaces_searched == [HOME, "t1", "t2", "t3"]
    assert out.namespaces_skipped == ["t4"]


async def test_under_a_full_pool_no_taken_up_read_is_sent_and_each_is_named(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a taken-up read is sent while the ClickHouse pool has no free slot for
    each of its statements, where it would wait in the pool's queue ahead of the home
    statements, or when what was left unread is not named in `degraded`."""
    world.namespace("t1", ("a", 0.9))
    world.namespace("t2", ("b", 0.8))
    this = await _search("this")
    asked: list[int] = []

    def _room_for_the_take_up_read_alone(slots: int) -> bool:
        asked.append(slots)
        return slots <= taken_up.TAKE_UP_READ_SLOTS

    monkeypatch.setattr(taken_up, "pool_has_room", _room_for_the_take_up_read_alone)
    out = await _search()
    assert asked == [taken_up.TAKE_UP_READ_SLOTS, 2 * taken_up.NAMESPACE_READ_SLOTS]
    assert _home(out) == _home(this)
    assert world.queries("t1") == [] and world.queries("t2") == []
    assert out.taken_up_results == [] and out.namespaces_searched == [HOME]
    assert world.head_reads == []
    notes = degradations.current()
    assert "memory.search: taken_up_namespace_dropped (t1)" in notes
    assert "memory.search: taken_up_namespace_dropped (t2)" in notes

    # No room for the take-up read either: it is not sent, and the answer says so.
    monkeypatch.setattr(taken_up, "pool_has_room", lambda slots: False)
    reads = world.take_up_reads
    out = await _search()
    assert world.take_up_reads == reads
    assert _home(out) == _home(this) and out.taken_up_results == []
    assert any(n.startswith("memory.search: taken_up_unread") for n in degradations.current())


async def test_a_list_handed_over_is_read_without_room_for_a_take_up_read(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search inside `resolved`, which sends no take-up read, asks the pool
    for that read's slots and drops the namespaces handed over."""
    world.namespace("t1", ("a", 0.9))
    monkeypatch.setattr(
        taken_up, "pool_has_room", lambda slots: slots == taken_up.NAMESPACE_READ_SLOTS
    )
    with taken_up.resolved(["t1"], seconds=taken_up.BOUND_S):
        out = await _search()
    assert _keys(out) == [("t1", "a")]


async def test_the_dense_read_of_a_taken_up_namespace_is_sent_so_that_a_cut_stops_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the dense read of a taken-up namespace is sent without `readonly`:
    ClickHouse then runs a read `finish` cut to the read deadline. The home read, which
    nothing cuts, carries no such setting."""
    import server.memory.app.retrieval as retrieval
    from server.core import ch as ch_mod

    world.namespace("t1", ("a", 0.9))
    sent: dict[str, Any] = {}

    async def _leg(q: Any, *, ch: Any = None) -> list[SearchHit]:
        sent[q.namespace] = ch_mod.statement_settings("SELECT 1").get("readonly")
        return list(world.env.hits_by_ns.get(q.namespace, []))

    monkeypatch.setattr(retrieval, "vector_search", _leg)
    out = await _search()
    assert _keys(out) == [("t1", "a")]
    assert sent == {HOME: None, "t1": 2}


# --- the speaker and stage of a taken-up hit ------------------------------------------

_ASSISTANT = ["source:claude-code", "source_role:assistant"]
_IDEA = "Run the unit suite with pytest -x -q before each commit"


def _assistant_preference(world: _World, ns: str, *keys: tuple[str, float]) -> None:
    """A taken-up namespace whose hits are coding preferences only the assistant said."""
    world.namespace(ns, *keys)
    world.env.hits_by_ns[ns] = [
        replace(h, memory_type="preference", content_excerpt=_IDEA)
        for h in world.env.hits_by_ns[ns]
    ]
    for key, _ in keys:
        world.heads[_id(ns, key)]["tags"] = _ASSISTANT


async def test_a_taken_up_hit_carries_the_speaker_and_stage_of_its_row(world: _World) -> None:
    """Fails when a taken-up hit's `said_by` and `stage` are not read from its current row
    as a home hit's are: an assistant-only coding preference reads undecided, and the
    same row pinned reads decided."""
    _assistant_preference(world, "t1", ("idea", 0.9))
    _assistant_preference(world, "t2", ("pinned", 0.8))
    world.heads[_id("t2", "pinned")]["pinned"] = 1
    wire = (await _search()).model_dump()["taken_up_results"]
    assert [(h["memory_key"], h["said_by"], h["stage"]) for h in wire] == [
        ("idea", "assistant", "undecided"),
        ("pinned", "assistant", "decided"),
    ]


async def test_a_taken_up_person_row_is_labelled_with_its_writer(world: _World) -> None:
    """Fails when a taken-up hit kept for one person carries no scope label, or a label
    that does not name the writer its current row records."""
    world.namespace("t1", ("theirs", 0.9))
    world.heads[_id("t1", "theirs")]["tags"] = ["scope:person", fact_scope.person_tag("o", ADA)]
    wire = (await _search()).model_dump()["taken_up_results"]
    assert [(h["fact_scope"], h["fact_scope_label"]) for h in wire] == [
        ("person", "(applies to ada@example.com)")
    ]


async def _taken_up_pack(world: _World, monkeypatch: pytest.MonkeyPatch, mode: str) -> Any:
    """context.pack's memories over the real search, whose home namespace has no hit."""
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    async def _no_writers(*a: Any, **k: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr("server.memory.store.actors_by_key", _no_writers)
    world.env.hits_by_ns[HOME] = []
    return await handle_context_pack(
        ContextPackInput(
            org="o",
            namespace=HOME,
            agent="a",
            query="how do I commit",
            mode=mode,
            namespace_scope="taken_up",
            only_sections=["memories"],
        )
    )


async def test_a_taken_up_hit_off_the_pack_line_gives_its_place(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a pack's taken-up memory kept for another session takes one of the three
    places, or when memory.search, an explicit read, leaves it out."""
    world.namespace("t1", ("other_session", 0.9), ("b", 0.8), ("c", 0.7), ("d", 0.6))
    world.heads[_id("t1", "other_session")]["tags"] = ["scope:session"]
    assert [key for _, key in _keys(await _search())] == ["other_session", "b", "c"]
    section = (await _taken_up_pack(world, monkeypatch, "task")).sections["taken_up_memories"]
    assert [f"memory:t1/{key} " in section for key in ("other_session", "b", "c", "d")] == [
        False,
        True,
        True,
        True,
    ]


async def test_an_undecided_taken_up_memory_is_labelled_in_a_task_pack_and_left_out_at_startup(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the startup primer prints a taken-up memory nobody decided, or a task
    pack prints it without its label and the legend that explains it."""
    _assistant_preference(world, "t1", ("test_run_before_commit", 0.9))
    startup = await _taken_up_pack(world, monkeypatch, "startup")
    assert _IDEA not in startup.rendered and "taken_up_memories" not in startup.sections

    task = await _taken_up_pack(world, monkeypatch, "task")
    legend, line = task.sections["taken_up_memories"].splitlines()
    assert legend == served_label.legend(["(undecided, said=assistant)"], writer_shown=True)
    assert line.endswith(f"] (undecided, said=assistant) {_IDEA}")
    assert line.startswith("- [memory:t1/test_run_before_commit by=")
