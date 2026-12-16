"""The sync engine skips the documents a claim answers as excluded.

The claim answer's `source.excluded` holds the upstream ids of the source's exclusion
list. The engine drops such an id from a listing before anything else, and reads the
list from each claim: `run_turn` keeps nothing between calls.
"""

from __future__ import annotations

from loom_source_worker.sync import SyncLimits
from test_sync_engine import _NO_COUNTS, _Server, _turn, _Upstream


async def test_an_excluded_id_is_not_fetched() -> None:
    """Fails when the reader sees a fetch or a removal check for an excluded id, when
    the server is asked for its copy or sent its upload, or when a document the list
    does not name is skipped with it."""
    upstream = _Upstream({"a": "text a", "b": "text b", "c": "text c"})
    upstream.fails["b"] = "protocol"  # a fetch of it would also ask whether it is gone
    server = _Server()
    server.excluded = ["b"]

    report = await _turn(server, upstream)

    assert upstream.fetched == ["a", "c"] and upstream.asked == []
    assert [put["document_id"] for put in server.sent("put")] == ["a", "c"]
    assert [asked.get("document_ids") for asked in server.sent("stored")] == [["a"], ["c"], None]
    assert report.outcome == "done" and report.listing == "complete"
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 2}


async def test_an_excluded_id_is_not_reported_absent_or_gone() -> None:
    """A full turn of a listed source holds copies of two excluded documents: the
    listing lacks one and reports the other removed. Fails when either is observed, and
    when a copy the listing lacks that is not excluded is no longer reported absent."""
    upstream = _Upstream({"a": "text a", "b": "text b"})
    upstream.listed_gone = ["x", "z"]
    server = _Server()
    server.excluded = ["b", "x", "y"]
    for held in ("b", "x", "y", "z", "old"):
        server.hold(held, "r-1", "text " + held)

    report = await _turn(server, upstream)

    assert sorted(server.observed()) == [("old", "absent"), ("z", "gone")]
    assert sorted(server.copies) == ["a", "b", "x", "y"]
    assert report.listing == "complete" and report.retired == 2
    assert report.counts == {**_NO_COUNTS, "listed": 1, "uploaded": 1, "absent": 1}


async def test_an_excluded_id_spends_no_budget() -> None:
    """Forty documents are listed, the first of them excluded, in a turn that may send
    39 uploads. Fails when the excluded one takes an upload: the turn is then cut
    before the last document and ends `partial`."""
    ids = [f"doc-{n:02d}" for n in range(40)]
    upstream = _Upstream({key: "text of " + key for key in ids}, page_size=40)
    server = _Server()
    server.excluded = [ids[0]]

    report = await _turn(server, upstream, limits=SyncLimits(documents_per_turn=39))

    assert upstream.fetched == ids[1:]
    assert sorted(server.copies) == ids[1:]
    assert report.listing == "complete"
    assert report.counts == {**_NO_COUNTS, "listed": 39, "uploaded": 39}
    assert server.commits[-1]["counts"] == report.counts


async def test_a_claim_answer_without_the_field_skips_nothing() -> None:
    """A server one release behind answers a claim with no `excluded`. Fails when the
    engine stops the turn on the missing field or skips a document: every listed
    document is fetched and uploaded, and the server's own refusal decides."""
    upstream = _Upstream({"a": "text a", "b": "text b"})
    server = _Server()
    server.excluded, server.sends_excluded = ["b"], False
    server.lean = False  # the answer is the op's whole output, so the field is absent
    assert "excluded" not in server._claim({}).structured["source"]

    report = await _turn(server, upstream)

    assert upstream.fetched == ["a", "b"]
    assert [put["document_id"] for put in server.sent("put")] == ["a", "b"]
    # The server stores nothing for the listed document and answers `unchanged`.
    assert sorted(server.copies) == ["a"]
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 1, "unchanged": 1}


async def test_the_list_is_read_from_each_claim() -> None:
    """Two turns of one engine process, the list emptied between them. Fails when the
    second turn skips what the first turn's claim excluded."""
    upstream = _Upstream({"a": "text a", "b": "text b"})
    server = _Server()
    server.excluded = ["b"]
    await _turn(server, upstream)
    assert sorted(server.copies) == ["a"]

    server.excluded = []
    report = await _turn(server, upstream)

    assert sorted(server.copies) == ["a", "b"]
    assert report.counts == {**_NO_COUNTS, "listed": 2, "uploaded": 1, "unchanged": 1}
