"""`memory.search` with `namespace_scope: taken_up` against a live server: a member's
search of a personal namespace answers that namespace's results as scope `this` does,
and up to three hits of a team namespace the member holds a grant on and took up."""

from __future__ import annotations

import statistics
import time
from typing import Any

import httpx
import pytest

from tests.integration._eventually import acl_change_adopted, overrides_adopted_sync, wait_until
from tests.integration._taken_up import (
    ASKED,
    DEPLOY,
    Shared,
    load_namespaces,
    shared_namespace,
)


@pytest.fixture
def shared(control_plane_url: str, mint_test_token: Any) -> Shared:
    return shared_namespace(control_plane_url, mint_test_token)


def test_a_member_who_took_the_namespace_up_gets_its_accepted_row(
    shared: Shared, ch_client: Any
) -> None:
    """Fails when the accepted row of a taken-up namespace is not answered, is answered
    among the home results, or lacks its namespace or the writer of its row."""
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()
    out = shared.taken_up_hit("decisions/deploy-day")
    [hit] = out["taken_up_results"]
    assert hit["namespace"] == shared.team
    assert DEPLOY in hit["content_excerpt"]
    [[actor]] = ch_client.query(
        "SELECT actor FROM loom.memory FINAL WHERE org = {org:String} AND namespace = {ns:String}"
        " AND memory_key = 'decisions/deploy-day'",
        parameters={"org": shared.org, "ns": shared.team},
    ).result_rows
    assert actor and hit["author"] == actor
    assert out["results"] == []
    assert out["namespaces_searched"] == [shared.home, shared.team]
    assert out["namespaces_skipped"] == []
    assert out["retrieval_work"]["taken_up_namespaces"] == 1
    # Another scope answers the list empty, and its hits carry no writer.
    assert shared.search("this")["taken_up_results"] == []


def test_a_member_who_did_not_take_it_up_gets_nothing(shared: Shared) -> None:
    """Fails when a grant alone, which is its sender's act, puts the namespace's rows or
    its name in the member's search."""
    shared.write("decisions/deploy-day", DEPLOY)

    def owner_finds_it() -> bool:
        body = {"namespace": shared.team, "agent": "a", "query": ASKED, "auto_touch": False}
        hits = shared.ok(shared.owner, "memory.search", body)["results"]
        return any(h["memory_key"] == "decisions/deploy-day" for h in hits)

    # Positive controls: the row is searchable, and the member reads it when asking.
    wait_until(owner_finds_it, max_wait=30.0, description="the team row to be searchable")
    listing = shared.ok(shared.member, "memory.list", {"namespace": shared.team, "agent": "*"})
    assert any(e["memory_key"] == "decisions/deploy-day" for e in listing["entries"])

    r = shared.post(
        shared.member,
        "memory.search",
        {"namespace": shared.home, "agent": "a", "query": ASKED, "namespace_scope": "taken_up"},
    )
    assert r.status_code == 200, r.text[:300]
    out = r.json()
    assert out["taken_up_results"] == []
    assert out["namespaces_searched"] == [shared.home]
    assert shared.team not in r.text and DEPLOY not in r.text


def test_a_proposal_nobody_accepted_never_appears(shared: Shared) -> None:
    """Fails when a proposal nobody accepted is answered as a taken-up hit, with or
    without the request's `include_proposed`."""
    proposed = "Production deploys move to Friday evenings after the release review."
    wrote = shared.write("decisions/deploy-day-proposal", proposed, proposed=True)
    assert wrote["status"] == "proposed", wrote
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()
    # The accepted row, written after the proposal, is answered: the proposal is not.
    shared.taken_up_hit("decisions/deploy-day")
    out = shared.search(query=proposed, include_proposed=True)
    assert "decisions/deploy-day-proposal" not in [h["memory_key"] for h in out["taken_up_results"]]
    assert proposed not in str(out)


def _ranking(out: dict[str, Any]) -> list[tuple[str, str]]:
    return [(h["namespace"], h["memory_key"]) for h in out["results"]]


def test_the_home_results_equal_those_of_scope_this(shared: Shared) -> None:
    """Fails when the taken-up read moves the home ranking: its keys, their order, their
    scores or the verdict."""
    notes = {
        "notes/deploys": "My deploy checklist: run the smoke tests before a production deploy.",
        "notes/review": "The release review happens on Tuesday morning.",
        "notes/lunch": "The canteen serves soup on Thursdays.",
    }
    for key, value in notes.items():
        shared.write(key, value, home=True)
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()

    def home_is_searchable() -> bool:
        return len(shared.search("this", top_k=10)["results"]) == len(notes)

    wait_until(home_is_searchable, max_wait=30.0, description="the home rows to be searchable")
    taken = shared.taken_up_hit("decisions/deploy-day", top_k=10)
    this = shared.search("this", top_k=10)
    assert _ranking(taken) == _ranking(this) and len(this["results"]) == len(notes)
    for got, want in zip(taken["results"], this["results"], strict=True):
        assert got["similarity"] == want["similarity"]
        assert got["rank_score"] == pytest.approx(want["rank_score"], abs=1e-4)
        assert "author" not in got
    for field in ("abstain", "abstain_code", "retrieval_risk", "candidates_total", "next"):
        assert taken[field] == this[field], field
    assert all(h["namespace"] == shared.home for h in taken["results"])


def test_the_home_search_abstains_and_the_taken_up_hit_is_answered(shared: Shared) -> None:
    """Fails when a home search with nothing to answer empties the taken-up hits too."""
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()
    out = shared.taken_up_hit("decisions/deploy-day")
    assert out["results"] == [] and out["abstain"] is True
    assert out["abstain_code"] == shared.search("this")["abstain_code"] == "no_match"


def test_a_copy_of_a_home_hit_is_dropped(shared: Shared) -> None:
    """Fails when a taken-up row whose content a home hit already serves is answered a
    second time."""
    shared.write("notes/deploy-day", DEPLOY, home=True)
    shared.write("decisions/deploy-day", DEPLOY)
    shared.write("decisions/deploy-freeze", f"{DEPLOY} No deploys in a freeze week.")
    shared.take_up()

    def home_serves_the_copy() -> bool:
        return "notes/deploy-day" in [h["memory_key"] for h in shared.search("this")["results"]]

    wait_until(home_serves_the_copy, max_wait=30.0, description="the home copy to be searchable")
    out = shared.taken_up_hit("decisions/deploy-freeze")
    assert [h["memory_key"] for h in out["taken_up_results"]] == ["decisions/deploy-freeze"]
    assert "notes/deploy-day" in [h["memory_key"] for h in out["results"]]


def test_a_high_sensitivity_row_never_appears(shared: Shared) -> None:
    """Fails when a row graded high in a taken-up namespace is answered."""
    secret = f"{DEPLOY} The deploy key is kept in the blue safe."
    shared.write("decisions/deploy-key", secret, sensitivity="high")
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()
    out = shared.taken_up_hit("decisions/deploy-day")
    assert [h["memory_key"] for h in out["taken_up_results"]] == ["decisions/deploy-day"]
    assert "blue safe" not in str(shared.search(query=secret))


def test_no_model_call_and_one_embedding_call(shared: Shared) -> None:
    """Fails when the taken-up read embeds the query again or calls a model."""
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()
    taken = shared.taken_up_hit("decisions/deploy-day")["retrieval_work"]
    this = shared.search("this")["retrieval_work"]
    counters = [k for k in this if k == "embedding_calls" or ("llm" in k and "calls" in k)]
    assert "embedding_calls" in counters and "llm_calls_total" in counters
    for name in counters:
        assert taken[name] == this[name], name
    assert taken["vector_queries"] == this["vector_queries"] + 1


def test_a_revoked_grant_stops_the_hits(shared: Shared) -> None:
    """Fails when a member whose grant was revoked is still answered the namespace's
    rows or its name."""
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()
    shared.taken_up_hit("decisions/deploy-day")
    revoke = {"namespace": shared.team, "subject": shared.member_subject}
    assert shared.ok(shared.owner, "grants.revoke", revoke)["revoked"] is True
    acl_change_adopted()

    def stopped() -> dict[str, Any] | None:
        out = shared.search()
        return out if not out["taken_up_results"] else None

    out = wait_until(stopped, max_wait=30.0, description="the revoke to stop the hits")
    assert out["namespaces_searched"] == [shared.home]
    assert shared.team not in str(out)


def test_a_taken_up_hit_is_receipted_and_served_under_its_namespace(
    shared: Shared, ch_client: Any
) -> None:
    """Fails when a taken-up hit leaves no read receipt or no served row, or leaves them
    under the home namespace."""
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()
    shared.taken_up_hit("decisions/deploy-day", auto_touch=True)
    scope = {"org": shared.org, "ns": shared.team}

    def receipted() -> list[Any]:
        return ch_client.query(
            "SELECT item_key FROM loom.read_receipts WHERE org = {org:String}"
            " AND namespace = {ns:String} AND operation = 'memory.search'",
            parameters=scope,
        ).result_rows

    def served() -> int:
        [[count]] = ch_client.query(
            "SELECT sum(served) FROM loom.memory_served_daily WHERE org = {org:String}"
            " AND namespace = {ns:String}",
            parameters=scope,
        ).result_rows
        return int(count)

    rows = wait_until(receipted, description="the taken-up hit's receipt")
    assert {key for (key,) in rows} == {"decisions/deploy-day"}
    assert wait_until(served, description="the taken-up hit's served row") >= 1
    home = {"org": shared.org, "ns": shared.home}
    assert not ch_client.query(
        "SELECT 1 FROM loom.read_receipts WHERE org = {org:String} AND namespace = {ns:String}"
        " AND item_key = 'decisions/deploy-day'",
        parameters=home,
    ).result_rows


def test_taken_up_under_an_all_mine_default_reads_no_less(
    shared: Shared, mint_test_token: Any
) -> None:
    """Fails when, on a deployment whose default reads every namespace of the caller, a
    `taken_up` request reads less than `all_mine` or answers a second list."""
    shared.write("decisions/deploy-day", DEPLOY)
    shared.take_up()
    shared.taken_up_hit("decisions/deploy-day")
    operator = mint_test_token(org="*", roles=["platform_admin"], subject="taken-up-operator")

    def default_scope(**body: Any) -> httpx.Response:
        return httpx.post(
            f"{shared.base}/v1/admin/settings.set",
            json={"name": "memory_search_default_namespace_scope", **body},
            headers={"Authorization": f"Bearer {operator}"},
            timeout=30.0,
        )

    assert default_scope(value="all_mine").status_code == 200
    try:

        def settled() -> dict[str, Any] | None:
            out = shared.search()
            return out if (shared.team, "decisions/deploy-day") in _ranking(out) else None

        taken = wait_until(settled, max_wait=30.0, description="the default to be all_mine")
        all_mine = shared.search("all_mine")
        assert _ranking(taken) == _ranking(all_mine)
        assert taken["taken_up_results"] == [] == all_mine["taken_up_results"]
        assert taken["namespaces_searched"] == all_mine["namespaces_searched"]
        assert "taken_up_namespaces" not in taken["retrieval_work"]
    finally:
        cleared = default_scope(clear=True)
        assert cleared.status_code == 200, cleared.text
        overrides_adopted_sync()  # every process serves the shipped scope again


def test_memory_ask_refuses_the_value(shared: Shared) -> None:
    """Fails when `memory.ask`, `search.query` or `memory.search_trace` takes the value."""
    body = {"namespace": shared.home, "agent": "a", "query": ASKED, "namespace_scope": "taken_up"}
    assert shared.post(shared.member, "memory.ask", body).status_code == 422
    assert shared.post(shared.member, "search.query", body).status_code == 422
    assert shared.post(shared.member, "memory.search_trace", body).status_code == 422


# --- stress ---------------------------------------------------------------------------

_WARM_UP, _MEASURED = 5, 30
_BOUND_MS = 300.0
# The notes of a namespace whose read was cut, and of an unread row read.
_DROPPED = "memory.search: taken_up_namespace_dropped"
_ROWS_UNREAD = "memory.search: taken_up_rows_unread"


@pytest.mark.slow
def test_three_namespaces_of_50k_rows_add_less_than_the_bound(
    control_plane_url: str, mint_test_token: Any, ch_client: Any
) -> None:
    """Fails when reading three taken-up namespaces of 50,000 embedded rows each adds
    more than 300 ms times the latency multiplier to the p95 of a search of the home
    namespace, when a search leaves a namespace out without naming it in `degraded`,
    or when half of the searches or more leave one out. A namespace with no answer at
    its share of the taken-up budget is cut by design and the answer names it, so not
    every search answers all three: the floor shows that the reads of namespaces of
    this size ran. The exact bound, counted from the home answer, is the unit test's:
    `test_one_deadline_bounds_the_namespace_reads_and_the_row_read`."""
    from server.settings import settings

    # One row of each namespace matches the query, so every measured search answers
    # three hits and makes the row read too.
    asked = "the deploy day of the team is Tuesday after the release review"
    s, teams = load_namespaces(control_plane_url, mint_test_token, ch_client, asked)

    def answers_all_three() -> bool:
        return len(s.search(query=asked)["taken_up_results"]) == 3

    wait_until(answers_all_three, max_wait=60.0, description="a hit of each namespace")

    complete = cut_short = rows_unread = 0

    def p95(scope: str) -> float:
        nonlocal complete, cut_short, rows_unread
        taken: list[float] = []
        for n in range(_WARM_UP + _MEASURED):
            started = time.perf_counter()
            out = s.search(scope, query=asked)
            if n < _WARM_UP:
                continue
            taken.append((time.perf_counter() - started) * 1000)
            if scope == "taken_up":
                notes = out.get("degraded") or []
                answered = {h["namespace"] for h in out["taken_up_results"]}
                cut = {t for t in teams if f"{_DROPPED} ({t})" in notes}
                # No silent drop: a namespace with no hit is named as cut at its bound,
                # or the answer says that the rows of the hits were not read.
                unread = any(note.startswith(_ROWS_UNREAD) for note in notes)
                assert unread or answered | cut == set(teams), (sorted(answered), notes)
                complete += answered == set(teams) and not cut
                cut_short += bool(cut)
                rows_unread += unread
        return statistics.quantiles(taken, n=20)[18]

    this, taken_up = p95("this"), p95("taken_up")
    print(
        f"p95 this={this:.0f} ms taken_up={taken_up:.0f} ms over {_MEASURED} searches each;"
        f" {complete} answered all three namespaces, {cut_short} named a cut namespace,"
        f" {rows_unread} named unread rows"
    )
    # The taken-up part is held to its bound from the home answer on. The three reads
    # run beside the home search and wait with it for the cores: end to end they are
    # held to the bound times latency_budget_multiplier.
    assert taken_up - this <= _BOUND_MS * settings.latency_budget_multiplier, (this, taken_up)
    assert complete > _MEASURED // 2, f"{complete} of {_MEASURED} answered all three namespaces"
