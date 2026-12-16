"""`match: "all"` and `contains` on knowledge.search against a running server and its
ClickHouse: every mode keeps only the chunks that hold every word or the literal, a
literal alone lists its documents by date, the refusal carries its code, another
organization's document is never returned, and while documents are written no lookup
of a planted literal misses its row."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"
MODES = ("hybrid", "semantic", "lexical")
SETTING = "max-insert-threads"
UUID = "3f2a9c1e-7b4d-4e8a-9c0f-5d6e7f8a9b0c"
LINE = '"Connection reset by peer"'


async def _post(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> httpx.Response:
    return await c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})


def _entry(uri: str, text: str, title: str = "") -> dict[str, Any]:
    return {"source_uri": uri, "title": title or uri, "content": text}


async def _write(c: httpx.AsyncClient, org: str, entries: list[dict[str, Any]]) -> None:
    """Add `entries`, sent again after a rate limit: these tests are about what a search
    reads, not the pace of the writes."""
    r = await past_rate_limit(
        lambda: _post(c, "knowledge.bulk_add", org, entries=entries, replace=True)
    )
    assert r.status_code == 200, r.text


async def _search(c: httpx.AsyncClient, org: str, **body: Any) -> list[dict[str, Any]]:
    """The hits of one search of the test's own namespace, sent again after a rate
    limit. The build under test serves every field sent."""
    request = {"query": "worker report", "namespace_scope": "this", "top_k": 20, **body}
    r = await past_rate_limit(lambda: _post(c, "knowledge.search", org, **request))
    assert r.status_code == 200, r.text
    answer = r.json()
    assert "ignored_args" not in answer, answer["ignored_args"]
    return list(answer["results"])


def _uris(hits: list[dict[str, Any]]) -> set[str]:
    return {hit["source_uri"] for hit in hits}


@pytest.mark.asyncio
async def test_match_all_and_contains_narrow_every_mode(control_plane_url: str) -> None:
    """Fails when a mode returns a chunk that lacks a word of a `match: "all"` query or
    the literal of `contains`, when the literal is matched as words, when its case
    matters, when an absent literal is not an empty page, or when a search ordered by
    date still needs a word beside the literal."""
    org = unique_org("match-contains")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _write(
            c,
            org,
            [
                _entry("both", "The harbour pilot boards the vessel at the outer buoy."),
                _entry("title-word", "The pilot boards the vessel at the buoy.", "Harbour"),
                _entry("one-word", "The harbour master signs the worker report."),
                _entry("setting", f"Raise {SETTING} before the backfill worker runs."),
                _entry("setting-words", "Raise max insert threads; threads-insert-max is not it."),
                _entry("uuid", f"The worker report names request {UUID.upper()} twice."),
                _entry("line", f"The worker log says {LINE} at boot."),
                _entry("line-words", "The peer reset the connection by hand."),
            ],
        )
        for mode in MODES:
            every = await _search(c, org, query="harbour pilot", match="all", search_mode=mode)
            assert _uris(every) == {"both", "title-word"}, mode
            assert _uris(await _search(c, org, contains=SETTING, search_mode=mode)) == {"setting"}
            folded = await _search(c, org, contains=SETTING.upper(), search_mode=mode)
            assert _uris(folded) == {"setting"}, mode
            assert _uris(await _search(c, org, contains=UUID, search_mode=mode)) == {"uuid"}
            assert _uris(await _search(c, org, contains=LINE.lower(), search_mode=mode)) == {"line"}
            assert await _search(c, org, contains="no-such-literal", search_mode=mode) == []
        # Without `match`, one word is enough for the lexical leg.
        any_word = await _search(c, org, query="harbour pilot", search_mode="lexical")
        assert _uris(any_word) == {"both", "title-word", "one-word"}
        # Both at once: every word and the literal.
        both = await _search(
            c, org, query="worker backfill", match="all", contains=SETTING, search_mode="lexical"
        )
        assert _uris(both) == {"setting"}
        # Ordered by date, the literal alone says which documents to list.
        dated = {"search_mode": "lexical", "order": "recent"}
        assert _uris(await _search(c, org, query="", contains=UUID[4:-4], **dated)) == {"uuid"}
        assert await _search(c, org, query="", contains="no-such-literal", **dated) == []


@pytest.mark.asyncio
async def test_too_many_words_and_an_empty_literal_are_refused(control_plane_url: str) -> None:
    """Fails when a `match: "all"` over more words than the bound is served, carries
    another code or does not name the fix first, or when an empty or oversized literal
    reaches a statement."""
    org = unique_org("match-contains-refused")
    words = " ".join(f"word{i:02d}" for i in range(33))
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        over = await _post(c, "knowledge.search", org, query=words, match="all")
        assert over.status_code == 422, over.text
        detail = over.json()["detail"]
        assert detail["code"] == "TOO_MANY_TOKENS", detail
        assert detail["message"].startswith("Shorten the query, or use contains"), detail
        assert await _search(c, org, query=words) == []
        for literal in ("", "x" * 201):
            r = await _post(c, "knowledge.search", org, query="harbour", contains=literal)
            assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_a_literal_in_another_organization_is_not_returned(control_plane_url: str) -> None:
    """Both filters only narrow the scope the request reads: fails when a literal finds
    a document outside the caller's organization and namespace."""
    mine, theirs = unique_org("match-contains-mine"), unique_org("match-contains-theirs")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _write(c, theirs, [_entry("theirs", f"Request {UUID} failed in the worker.")])
        await _write(c, mine, [_entry("mine", "The worker report holds no request id.")])
        for mode in MODES:
            assert await _search(c, mine, contains=UUID, search_mode=mode) == []
            assert _uris(await _search(c, theirs, contains=UUID, search_mode=mode)) == {"theirs"}


def _literals(n: int) -> tuple[str, str]:
    """The UUID and the hyphenated name planted in document `n`."""
    return f"{n:08x}-7b4d-4e8a-9c0f-{n:012x}", f"shard-{n:04d}-replica-quorum"


@pytest.mark.asyncio
async def test_eight_literal_lookups_during_inserts_miss_no_planted_row(
    control_plane_url: str,
) -> None:
    """Eight documents each hold two planted literals. While four batches of documents
    that hold the same words apart are written, eight lookups run at once, round after
    round, each for one planted literal: whole, in another case, or cut inside its
    first and last word. Fails when a lookup misses its planted document, in a part
    written a moment ago or in an older one, or returns a document that does not hold
    the literal."""
    org = unique_org("match-contains-inserts")
    planted = {f"planted-{n}": _literals(n + 1) for n in range(8)}

    def needles(n: int, round_: int) -> str:
        """Lookup `n` of a round: a UUID or a name, as written, upper-cased or cut."""
        uuid, name = planted[f"planted-{n}"]
        literal = (uuid, name)[(n + round_) % 2]
        return (literal, literal.upper(), literal[2:-2])[(n + round_) % 3]

    def noise(batch: int) -> list[dict[str, Any]]:
        """Documents that hold every word of a planted literal, never the literal."""
        return [
            _entry(
                f"noise-{batch}-{n}",
                f"The worker report {batch} lists {uuid.replace('-', ' ')} and "
                f"{name.replace('-', ' ')} apart, and replica-quorum-shard-{n:04d} reversed.",
            )
            for n, (uuid, name) in enumerate(planted.values())
        ]

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        await _write(
            c,
            org,
            [
                _entry(uri, f"The worker report of {name} names request {uuid} once.")
                for uri, (uuid, name) in planted.items()
            ],
        )
        writing = asyncio.Event()

        async def insert() -> None:
            try:
                for batch in range(4):
                    await _write(c, org, noise(batch))
                    writing.set()
            finally:
                writing.set()  # a write that fails ends the rounds, which then raise it

        async def lookup(n: int, round_: int) -> tuple[str, str, list[dict[str, Any]]]:
            needle = needles(n, round_)
            mode = MODES[(n + round_) % 3]
            return f"planted-{n}", needle, await _search(c, org, contains=needle, search_mode=mode)

        writer = asyncio.create_task(insert())
        rounds: list[list[tuple[str, str, list[dict[str, Any]]]]] = []
        # Rounds run until the writer is done and one more after it; at least one starts
        # after the first batch landed, so a lookup reads beside a fresh part.
        while not writer.done() or len(rounds) < 2:
            rounds.append(await asyncio.gather(*(lookup(n, len(rounds)) for n in range(8))))
            await writing.wait()
        await writer
        rounds.append(await asyncio.gather(*(lookup(n, len(rounds)) for n in range(8))))
        everything = await _search(c, org, query="worker report", search_mode="lexical", top_k=100)

    assert len(_uris(everything)) == 8 + 4 * 8, "every planted and every noise document is live"
    for round_ in rounds:
        for uri, needle, hits in round_:
            assert _uris(hits) == {uri}, (needle, hits)
            assert all(needle.lower() in hit["content"].lower() for hit in hits), needle
