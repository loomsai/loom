"""The sync engine sends a document's access list only to a server that stores lists.

A claim answer lists `access_lists` among its `server_features` when the server stores
the list a put carries, and the turn's `access` says whether the source's copies are
read by their lists (`mirrored`) or by every reader of the namespace. A document the
reader fetched with a list never reaches a server without the word, and a mirrored turn
sends a document again once its copy's list is past half the turn's bound.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from loom_source_worker.sync import ACCESS_LISTS, SyncLimits
from loom_source_worker.sync_types import SyncAccess
from test_sync_engine import _NO_COUNTS, _Clock, _ok, _Server, _turn, _Upstream

_NOW = datetime(2026, 6, 1, 12, tzinfo=UTC)
_LIST = SyncAccess(
    emails=("ana@example.com",),
    groups=("eng",),
    domains=("example.com",),
    anyone=False,
    checked_at=_NOW.isoformat(),
)
# `_LIST` as a put carries it.
_SENT = {
    "emails": ["ana@example.com"],
    "groups": ["eng"],
    "domains": ["example.com"],
    "anyone": False,
    "checked_at": _NOW.isoformat(),
}


def _wall() -> _Clock:
    """The wall clock at `_NOW`; the deadline's clock stays at 0."""
    wall = _Clock()
    wall.t = _NOW.timestamp()
    return wall


def _listed(*with_list: str, ids: str = "abcd") -> _Upstream:
    """One document per letter of `ids`; those in `with_list` are fetched with `_LIST`."""
    upstream = _Upstream({key: "text " + key for key in ids})
    upstream.access = dict.fromkeys(with_list, _LIST)
    return upstream


def _server(access: str = "mirrored", *, bound_s: int = 3600) -> _Server:
    """A server that stores lists, with the source assigned as `access`."""
    server = _Server()
    server.features = [ACCESS_LISTS]
    server.access = access
    server.lag_bound_s = bound_s if access == "mirrored" else 0
    return server


def _puts(server: _Server) -> list[str]:
    return [put["document_id"] for put in server.sent("put")]


@pytest.mark.parametrize("features", [None, [], ["a_later_word"]])
async def test_without_the_capability_a_listed_document_is_withheld(
    features: list[str] | None,
) -> None:
    """Fails when a document fetched with an access list is put to a server whose claim
    answer does not list `access_lists`, is counted other than once as `withheld_n1`, or
    keeps the documents without a list from uploading."""
    upstream, server = _listed("b"), _Server()
    server.features = features

    report = await _turn(server, upstream)

    assert upstream.fetched == ["a", "b", "c", "d"]
    assert _puts(server) == ["a", "c", "d"] and sorted(server.copies) == ["a", "c", "d"]
    assert all("access" not in put for put in server.sent("put"))
    counts = {**_NO_COUNTS, "listed": 4, "uploaded": 3, "withheld_n1": 1}
    assert report.counts == counts and server.commits[-1]["counts"] == counts
    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")


async def test_a_mirrored_turn_sends_the_list() -> None:
    """Fails when a mirrored turn's put leaves out the document's list or a field of
    it."""
    upstream, server = _listed(*"abcd"), _server()

    report = await _turn(server, upstream, wall=_wall())

    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 4}
    assert {put["document_id"]: put["access"] for put in server.sent("put")} == dict.fromkeys(
        "abcd", _SENT
    )
    assert {key: copy["checked_at"] for key, copy in server.copies.items()} == dict.fromkeys(
        "abcd", _NOW.isoformat()
    )


async def test_the_put_bound_measures_the_list() -> None:
    """Fails when a put whose list takes it over the channel's bound is sent, or is
    counted other than `too_large`."""
    upstream, server = _listed(*"bcd"), _server()
    many = tuple(f"person-{n:04d}@example.com" for n in range(200))
    upstream.access["a"] = SyncAccess(emails=many, checked_at=_NOW.isoformat())

    report = await _turn(server, upstream, limits=SyncLimits(max_put_bytes=2_000), wall=_wall())

    assert _puts(server) == ["b", "c", "d"]
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 3, "too_large": 1}


async def test_a_namespace_turn_sends_no_list() -> None:
    """Fails when a namespace source's put carries a list: its namespace admin chose
    every reader of the namespace, and the server refuses a list there."""
    upstream, server = _listed("a", "b"), _server("namespace")

    report = await _turn(server, upstream, wall=_wall())

    assert _puts(server) == ["a", "b", "c", "d"]
    assert all("access" not in put for put in server.sent("put"))
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 4}


async def test_access_missing_is_counted() -> None:
    """Fails when a mirrored turn's put of a document without a list is not sent, is
    counted other than `access_missing`, or ends the turn."""
    upstream, server = _listed("a", "c", "d"), _server()

    report = await _turn(server, upstream, wall=_wall())

    assert _puts(server) == ["a", "b", "c", "d"] and "access" not in server.sent("put")[1]
    assert sorted(server.copies) == ["a", "c", "d"]
    counts = {**_NO_COUNTS, "listed": 4, "uploaded": 3, "access_missing": 1}
    assert report.counts == counts and server.commits[-1]["counts"] == counts
    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")


@pytest.mark.parametrize(("access", "sent"), [("mirrored", ["a", "c", "d"]), ("namespace", ["d"])])
async def test_a_list_past_half_the_bound_is_sent_again(access: str, sent: list[str]) -> None:
    """The copies of `a` and `b` are at the listed revision; `a`'s list was read 40
    minutes ago, `b`'s 20, and `c`'s copy holds no time. Fails when a mirrored turn with
    a one-hour bound skips `a` or `c`, sends `b`, reads the age on the deadline's clock,
    or when a namespace turn sends any of them."""
    upstream, server = _listed(*"abcd"), _server(access)
    for key, ago in (("a", 40), ("b", 20)):
        at = (_NOW - timedelta(minutes=ago)).isoformat()
        server.hold(key, upstream.revision(key), "text " + key, checked_at=at)
    server.hold("c", upstream.revision("c"), "text c")

    report = await _turn(server, upstream, wall=_wall())

    assert upstream.fetched == _puts(server) == sent
    assert report.counts == {**_NO_COUNTS, "listed": 4, "unchanged": 3, "uploaded": 1}
    if access == "mirrored":
        copies = server.copies
        assert copies["a"]["checked_at"] == copies["c"]["checked_at"] == _NOW.isoformat()


@pytest.mark.parametrize("access", ["mirrored", "namespace"])
async def test_unchanged_answers_do_not_spend_the_put_budget_on_mirrored_turns(
    access: str,
) -> None:
    """Five documents are each answered `unchanged` in a turn that may send two uploads.
    Fails when a mirrored turn, which sends every document whose list is due, stops
    before the fifth, or when a namespace turn sends more than two."""
    upstream, server = _listed(*"abcde", ids="abcde"), _server(access)
    unchanged: dict[str, Any] = {"status": "unchanged", "source_uri": "source://x"}
    server.scripted["put"] = [_ok(unchanged) for _ in range(5)]

    report = await _turn(server, upstream, limits=SyncLimits(documents_per_turn=2), wall=_wall())

    if access == "mirrored":
        assert _puts(server) == list("abcde") and report.listing == "complete"
        assert report.counts == {**_NO_COUNTS, "listed": 5, "unchanged": 5}
    else:
        assert _puts(server) == ["a", "b"] and report.listing == "partial"


async def test_an_older_server_turn_reads_as_namespace() -> None:
    """A claim without `server_features`, a turn without `access` or a bound, and copies
    without `access_checked_at`. Fails when the turn errs, sends a copy at its revision
    again, or puts a document that carries a list."""
    upstream, server = _listed("c"), _Server()
    for key in "ab":
        server.hold(key, upstream.revision(key), "text " + key)

    report = await _turn(server, upstream, wall=_wall())

    assert (report.outcome, report.listing, report.error) == ("done", "complete", "")
    assert upstream.fetched == ["c", "d"] and _puts(server) == ["d"]
    assert report.counts == {
        **_NO_COUNTS,
        "listed": 4,
        "unchanged": 2,
        "uploaded": 1,
        "withheld_n1": 1,
    }


async def test_a_turn_capabilities_key_is_ignored(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a word in the turn, and not in the claim answer's one list, lets a
    document that carries a list be put."""
    upstream, server = _listed("a"), _Server()
    claim = server._claim

    def with_capabilities(arguments: dict[str, Any]) -> Any:
        answer = claim(arguments)
        answer.structured["source"]["capabilities"] = [ACCESS_LISTS]
        return answer

    monkeypatch.setattr(server, "_claim", with_capabilities)

    report = await _turn(server, upstream, wall=_wall())

    assert _puts(server) == ["b", "c", "d"]
    assert report.counts == {**_NO_COUNTS, "listed": 4, "uploaded": 3, "withheld_n1": 1}
