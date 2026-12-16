"""`memory.search` hands back the envelope signals a caller acts on, not just
the hits: a pending extraction, a degraded provider, the run's next step."""

from __future__ import annotations

from loom.memory import _search_result


def test_envelope_signals_ride_the_result() -> None:
    res = _search_result(
        {
            "results": [],
            "pending_extraction": 2,
            "degraded": ["rerank: input_order_kept (ReadTimeout)"],
            "next": "report the hits you used in run.complete",
        }
    )
    assert res.pending_extraction == 2
    assert res.degraded == ("rerank: input_order_kept (ReadTimeout)",)
    assert res.next == "report the hits you used in run.complete"


def test_taken_up_hits_ride_the_result_apart_from_the_home_hits() -> None:
    hit = {"memory_type": "semantic", "content_excerpt": "x", "distance": 0.1, "similarity": 0.9}
    res = _search_result(
        {
            "results": [hit | {"memory_key": "home", "namespace": "mine"}],
            "taken_up_results": [
                hit | {"memory_key": "named", "namespace": "team-a", "author": "writer-a"},
                hit | {"memory_key": "unnamed", "namespace": "team-b", "author": ""},
            ],
        }
    )
    assert [(h.memory_key, h.namespace, h.author) for h in res] == [("home", "mine", None)]
    assert [(h.memory_key, h.namespace, h.author) for h in res.taken_up_results] == [
        ("named", "team-a", "writer-a"),
        ("unnamed", "team-b", ""),
    ]


def test_the_searched_and_skipped_namespaces_and_the_next_page_ride_the_result() -> None:
    """Fails when the result drops a namespace the search left out, or the handle a
    search sent with `paging` asked for."""
    res = _search_result(
        {
            "results": [],
            "namespaces_searched": ["mine", "team-a"],
            "namespaces_skipped": ["team-b"],
            "next_page": "handle-1",
        }
    )
    assert res.namespaces_searched == ("mine", "team-a")
    assert res.namespaces_skipped == ("team-b",)
    assert res.next_page == "handle-1"


def test_an_older_server_leaves_the_defaults() -> None:
    res = _search_result({"results": []})
    assert (res.pending_extraction, res.degraded, res.next) == (0, (), "")
    assert res.taken_up_results == ()
    assert (res.namespaces_searched, res.namespaces_skipped, res.next_page) == ((), (), "")
