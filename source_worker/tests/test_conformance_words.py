"""Each capability word's criterion on its recorded fixture pair: the `meets` recording
proves the word, the `breaks` one fails it with the rule its `expected_result.json`
names. Around them: what the harness reports for a word with no criterion, a word not
claimed, missing or changed fixtures, a request the recording does not hold, a reader
that ends a failed listing complete, and the live checks a word proven on its recording
then runs against the upstream."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import shutil
from collections.abc import AsyncIterator, Callable
from functools import partial
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlencode

import httpx
import pytest
from conformance_fakes import PAIRS, RAN_AT, block, outcome, qualified, subject
from loom_source_worker.budget import observation
from loom_source_worker.conformance import criteria
from loom_source_worker.conformance.fake_upstream import Faults, Recorded
from loom_source_worker.conformance.fixtures import load_fixtures
from loom_source_worker.conformance.harness import (
    CapabilityResult,
    CheckResult,
    Subject,
    WordResult,
    run,
)
from loom_source_worker.conformance.spec import WORDS, Conformance
from loom_source_worker.service_backend import Profile, ServiceBackend, Upstream, parse_profile
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import Listed, Page, ReaderError, SourceReader, SyncDocument
from site_fakes import BINDING
from table_fakes import secret


@pytest.fixture
async def backends() -> AsyncIterator[list[ServiceBackend]]:
    opened: list[ServiceBackend] = []
    yield opened
    for backend in opened:
        await backend.aclose()


def test_every_word_with_a_criterion_has_its_pair() -> None:
    assert sorted(path.name for path in PAIRS.iterdir()) == sorted(criteria.CRITERIA)
    for word in criteria.CRITERIA:
        assert sorted(path.name for path in (PAIRS / word).iterdir()) == ["breaks", "meets"]


@pytest.mark.parametrize("word", sorted(criteria.CRITERIA))
async def test_the_meets_recording_proves_the_word(
    word: str, backends: list[ServiceBackend]
) -> None:
    result = await qualified(subject(PAIRS / word / "meets", backends))
    assert outcome(result, word) == ("proven", "")
    assert {r.word for r in result.results if r.outcome == "not_claimed"} == set(WORDS) - {word}
    assert result.declared_proven()


@pytest.mark.parametrize("word", sorted(criteria.CRITERIA))
async def test_the_breaks_recording_fails_the_word_with_its_rule(
    word: str, backends: list[ServiceBackend]
) -> None:
    pair = PAIRS / word / "breaks"
    expected = json.loads((pair / "expected_result.json").read_text())
    result = await qualified(subject(pair, backends))
    assert expected["word"] == word
    assert outcome(result, word) == (expected["outcome"], expected["reason"])
    assert not result.declared_proven()


async def test_a_claimed_word_without_a_criterion_fails_and_others_are_not_claimed(
    backends: list[ServiceBackend],
) -> None:
    pair = PAIRS / "listing" / "meets"
    result = await qualified(subject(pair, backends, words=["listing", "search"]))
    assert outcome(result, "listing") == ("proven", "")
    assert outcome(result, "search") == ("failed", "no_criterion")
    assert outcome(result, "relations") == ("not_claimed", "")
    assert [r.word for r in result.results] == list(WORDS)
    assert {r.fixture for r in result.results if r.outcome != "not_claimed"} == {"fixtures"}


async def test_a_spec_without_fixtures_proves_nothing() -> None:
    plain = Subject(
        spec_digest="b" * 64,
        conformance=Conformance(words=("listing", "service_auth")),
        make_reader=_unread,
        credential_mode="service",
    )
    result = await qualified(plain)
    assert outcome(result, "listing") == ("failed", "no_fixtures")
    assert outcome(result, "service_auth") == ("failed", "no_fixtures")


async def test_fixtures_that_moved_off_their_digest_prove_nothing(
    tmp_path: Path, backends: list[ServiceBackend]
) -> None:
    pair = PAIRS / "listing" / "meets"
    copied = tmp_path / "fixtures"
    shutil.copytree(pair / "fixtures", copied)
    pinned = block(pair)["fixtures_sha256"]
    robots = copied / "e0" / "robots.json"
    robots.write_bytes(robots.read_bytes() + b"\n")
    result = await qualified(subject(pair, backends, fixtures=copied, sha256=pinned))
    assert outcome(result, "listing") == ("failed", "fixtures_digest")

    result = await qualified(subject(pair, backends, fixtures=tmp_path / "absent", sha256=pinned))
    assert outcome(result, "listing") == ("failed", "fixtures_missing")


async def test_a_request_the_recording_does_not_hold_fails_the_word(
    tmp_path: Path, backends: list[ServiceBackend]
) -> None:
    pair = PAIRS / "listing" / "meets"
    copied = tmp_path / "fixtures"
    shutil.copytree(pair / "fixtures", copied)
    (copied / "e0" / "sitemap-guides.json").unlink()
    result = await qualified(subject(pair, backends, fixtures=copied))
    assert outcome(result, "listing") == ("failed", "fixture_miss")


async def _unread(upstream: Recorded | None, faults: Faults) -> SourceReader:
    raise AssertionError("no reader is read")


class _Items:
    """A reader that lists `/items` a page a request, following each page's `next`, and
    reads a document at `/item?id=`: a 404 is gone, a 200 present, a 429 raises
    `rate_limited` as the service's readers do, and any other answer is unknown. A
    listing call that fails raises."""

    budgeted: ClassVar[bool] = False
    # Whether a listing whose call failed ends complete anyway: the mistake
    # `complete_enumeration` catches.
    complete_on_error: ClassVar[bool] = False

    def __init__(self, transport: httpx.AsyncBaseTransport) -> None:
        self._transport = transport

    @staticmethod
    async def _get(client: httpx.AsyncClient, path: str, **params: str) -> httpx.Response:
        try:
            return await client.get(path, params=params)
        except httpx.TimeoutException:
            raise ReaderError("timeout") from None

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=self._transport, base_url="https://items.example.com")

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        number = checkpoint or "1"
        async with self._client() as client:
            while number:
                answer = await self._get(client, "/items", page=number)
                if answer.status_code != 200:
                    if not self.complete_on_error:
                        raise ReaderError("upstream_unavailable")
                    yield Page([], [], "", True)
                    return
                body = answer.json()
                items = [Listed(item, "", "", "", "") for item in body["ids"]]
                number = body["next"] or ""
                yield Page(items, [], number, not number, more=bool(number))

    async def _document(self, document_id: str) -> httpx.Response:
        async with self._client() as client:
            return await self._get(client, "/item", id=document_id)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        answer = await self._document(document_id)
        if answer.status_code != 200:
            raise ReaderError("upstream_unavailable")
        return SyncDocument(document_id, document_id, answer.text, "", "", "")

    async def removed(self, document_id: str, *, deadline: float) -> Any:
        try:
            answer = await self._document(document_id)
        except ReaderError:
            return "unknown"
        if answer.status_code == 429:
            raise ReaderError("rate_limited")
        return {404: "gone", 200: "present"}.get(answer.status_code, "unknown")


class _CompleteAfterError(_Items):
    complete_on_error = True


class _UpstreamItems:
    """`_Items` as a service reader of an upstream that needs a credential reads it:
    every request goes through the profile's `upstream`, which sends the credential. A
    429 raises `rate_limited` with the answer, and a lookup answered with a status in
    `gone_on` reads gone."""

    budgeted: ClassVar[bool] = True

    def __init__(self, upstream: Upstream, gone_on: frozenset[int]) -> None:
        self._upstream, self._gone_on = upstream, gone_on

    async def _get(self, path: str, deadline: float, **params: str) -> httpx.Response:
        answer = await self._upstream.get(f"{path}?{urlencode(params)}", deadline=deadline)
        if answer.status_code == 429:
            raise ReaderError("rate_limited", observation=observation(429, answer.headers))
        return answer

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        number = checkpoint or "1"
        while number:
            answer = await self._get("/items", deadline, page=number)
            if answer.status_code != 200:
                raise ReaderError("upstream_unavailable")
            body = answer.json()
            number = body["next"] or ""
            items = [Listed(item, "", "", "", "") for item in body["ids"]]
            yield Page(items, [], number, not number, more=bool(number))

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        answer = await self._get("/item", deadline, id=document_id)
        if answer.status_code != 200:
            raise ReaderError("upstream_unavailable")
        return SyncDocument(document_id, document_id, answer.text, "", "", "")

    async def removed(self, document_id: str, *, deadline: float) -> Any:
        try:
            answer = await self._get("/item", deadline, id=document_id)
        except ReaderError as e:
            if e.code == "rate_limited":
                raise
            return "unknown"
        if answer.status_code in self._gone_on:
            return "gone"
        return "present" if answer.status_code == 200 else "unknown"


class _Credentialed:
    """The reader class of `_UpstreamItems`, as a service registers it."""

    def __init__(
        self, profile: Profile, *, gone_on: frozenset[int] = frozenset({404}), **network: Any
    ) -> None:
        assert profile.upstream is not None and profile.upstream.sends_credential
        self._upstream, self._gone_on = profile.upstream, gone_on

    def reader(self, binding: SyncBinding) -> SourceReader:
        return _UpstreamItems(self._upstream, self._gone_on)


def credentialed_profile(
    directory: Path, origin: Callable[[httpx.Request], httpx.Response]
) -> Profile:
    """A profile of `_Credentialed`, read as `items`, that claims `listing` and
    `removal_evidence` on a recording in `directory`, its credential in a secret file there
    and its origin answered by `origin`."""
    _items_recording(
        directory / "fixtures",
        after={"1": {"ids": ["a"], "next": "2"}, "2": {"ids": ["b"], "next": None}},
        documents={"a": "text a", "c": None},
        deleted="c",
        unchanged=["a"],
    )
    document = {
        "reader": "items",
        "origin": "https://items.example.com",
        "credential_file": str(secret(directory / "token", "a-token")),
        "conformance": block(
            PAIRS / "listing" / "meets",
            fixtures=directory / "fixtures",
            words=["listing", "removal_evidence"],
        ),
    }
    return parse_profile(json.dumps(document).encode(), transport=httpx.MockTransport(origin))


def credentialed(profile: Profile, gone_on: frozenset[int] = frozenset({404})) -> ServiceBackend:
    """A service that runs `profile` with `_Credentialed` as its `items` reader."""
    return ServiceBackend([profile], {"items": partial(_Credentialed, gone_on=gone_on)})


_ITEMS = {"1": {"ids": ["a", "b"], "next": "2"}, "2": {"ids": ["c"], "next": None}}


def _exchange(path: str, query: dict[str, str], status: int, body: str) -> str:
    return json.dumps(
        {
            "request": {"method": "GET", "path": path, "query": query},
            "response": {"status": status, "body": body},
        }
    )


def _items_recording(
    directory: Path,
    pages: dict[str, Any] = _ITEMS,
    *,
    after: dict[str, Any] | None = None,
    documents: dict[str, str | None] | None = None,
    **expect: Any,
) -> None:
    """A recording `_Items` reads: its `pages` by number in `e0`; with `after`, those of
    `e1` and its `documents`, each a text or None for one that is gone."""
    epochs = {"e0": (pages, {})}
    if after is not None:
        epochs["e1"] = (after, documents or {})
    for epoch, (listed, read) in epochs.items():
        folder = directory / epoch
        folder.mkdir(parents=True)
        for number, body in listed.items():
            exchange = _exchange("/items", {"page": number}, 200, json.dumps(body))
            (folder / f"items-{number}.json").write_text(exchange)
        for document_id, text in read.items():
            exchange = _exchange(
                "/item", {"id": document_id}, 404 if text is None else 200, text or ""
            )
            (folder / f"item-{document_id}.json").write_text(exchange)
    manifest = {
        "version": 1,
        "transport": "http",
        "epochs": list(epochs),
        "expect": {"ids": list("abc"), **expect},
    }
    (directory / "manifest.json").write_text(json.dumps(manifest))


def _items_subject(
    fixtures: Path,
    words: list[str],
    reader: type[_Items] = _Items,
    *,
    now: httpx.AsyncBaseTransport | None = None,
) -> Subject:
    """A spec of `reader` that claims `words` on `fixtures`, and reads the upstream `now`
    live."""

    async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
        transport = now if upstream is None else upstream.transport(faults)
        assert transport is not None, "this spec reads no upstream live"
        built: SourceReader = reader(transport)
        return built

    pair = PAIRS / "listing" / "meets"
    conformance = Conformance.model_validate_json(
        json.dumps(block(pair, fixtures=fixtures, words=words))
    )
    return Subject("c" * 64, conformance, make_reader, "none")


async def test_a_listing_that_ends_complete_after_an_error_fails(tmp_path: Path) -> None:
    _items_recording(tmp_path / "fixtures")
    words = ["complete_enumeration"]
    result = await qualified(_items_subject(tmp_path / "fixtures", words, _CompleteAfterError))
    assert outcome(result, "complete_enumeration") == ("failed", "complete_after_error")
    result = await qualified(_items_subject(tmp_path / "fixtures", words))
    assert outcome(result, "complete_enumeration") == ("proven", "")


async def test_a_listing_whose_cursors_cycle_fails_before_the_deadline(tmp_path: Path) -> None:
    """Fails when a reader that pages 1, 2, 1 and on through the recording is walked
    until the deadline instead of failing at the walk's page bound."""
    cycle = {"1": {"ids": ["a", "b"], "next": "2"}, "2": {"ids": ["c"], "next": "1"}}
    _items_recording(tmp_path / "fixtures", cycle)
    started = asyncio.get_running_loop().time()
    result = await qualified(_items_subject(tmp_path / "fixtures", ["listing"]))
    assert outcome(result, "listing") == ("failed", "too_many_pages")
    assert asyncio.get_running_loop().time() - started < 30


async def test_a_criterion_that_raises_fails_its_own_word_alone(tmp_path: Path) -> None:
    _items_recording(tmp_path / "fixtures")

    async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
        raise RuntimeError("the reader could not be built")

    pair = PAIRS / "listing" / "meets"
    conformance = Conformance.model_validate_json(
        json.dumps(
            block(pair, fixtures=tmp_path / "fixtures", words=["listing", "service_auth"])
            | {"scopes": ["items:read"]}
        )
    )
    result = await qualified(Subject("d" * 64, conformance, make_reader, "service"))
    assert outcome(result, "listing") == ("failed", "harness_error")
    assert outcome(result, "service_auth") == ("proven", "")


async def test_a_word_whose_time_ran_out_fails_deadline(tmp_path: Path) -> None:
    _items_recording(tmp_path / "fixtures")

    async def make_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
        await asyncio.Event().wait()
        raise AssertionError("never reached")

    pair = PAIRS / "listing" / "meets"
    conformance = Conformance.model_validate_json(
        json.dumps(block(pair, fixtures=tmp_path / "fixtures"))
    )
    fixtures = load_fixtures(tmp_path / "fixtures", sha256=conformance.fixtures_sha256 or "")
    deadline = asyncio.get_running_loop().time() + 0.05
    result = await run(
        Subject("e" * 64, conformance, make_reader, "none"),
        fixtures,
        stage="offline",
        deadline=deadline,
        now=lambda: RAN_AT,
    )
    assert outcome(result, "listing") == ("failed", "deadline")


@pytest.mark.parametrize(
    ("gone_on", "expected"),
    [
        (frozenset({404}), ("proven", "")),
        (frozenset({404, 503}), ("failed", "transient_gone:server_error")),
    ],
)
async def test_a_reader_that_sends_through_its_profiles_upstream_reads_the_recording(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gone_on: frozenset[int],
    expected: tuple[str, str],
) -> None:
    """Fails when a replayed reader that sends its credential through the profile's
    `upstream` reaches the profile's origin: the recording would not answer it, no fault
    would be injected into its requests, and an offline run would read the upstream. Also
    when the upstream a replay sends through is left open once the qualification ends."""
    copies: list[Upstream] = []
    closed: list[Upstream] = []
    over, aclose = Upstream.over, Upstream.aclose

    def copied(upstream: Upstream, transport: httpx.AsyncBaseTransport) -> Upstream:
        copies.append(over(upstream, transport))
        return copies[-1]

    async def closing(upstream: Upstream) -> None:
        closed.append(upstream)
        await aclose(upstream)

    monkeypatch.setattr(Upstream, "over", copied)
    monkeypatch.setattr(Upstream, "aclose", closing)
    sent: list[httpx.Request] = []

    def origin(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(500)

    profile = credentialed_profile(tmp_path, origin)
    backend = credentialed(profile, gone_on)
    try:
        plan = backend.qualification_plan(
            dataclasses.replace(BINDING, reader="items", profile_digest=profile.digest)
        )
        assert plan is not None and plan.credential_mode == "service"
        result = await qualified(plan)
        assert copies and sorted(map(id, closed)) == sorted(map(id, copies))
    finally:
        await backend.aclose()
    assert outcome(result, "listing") == ("proven", "")
    assert outcome(result, "removal_evidence") == expected
    assert sent == []


class _Now(httpx.AsyncBaseTransport):
    """The upstream as a live check reads it: `pages(walk, number)` answers the page a
    listing asks for, its walks counted from 0, and a lookup of a document answers the
    status `lookups` names for it, 200 for any other. It keeps every page number and id
    it was asked for."""

    def __init__(
        self, pages: Callable[[int, str], dict[str, Any]], lookups: dict[str, int] | None = None
    ) -> None:
        self._pages, self._lookups = pages, lookups or {}
        self.listed: list[str] = []
        self.looked_up: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if request.url.path == "/item":
            self.looked_up.append(params["id"])
            return httpx.Response(self._lookups.get(params["id"], 200), text="text")
        self.listed.append(params["page"])
        walk = self.listed.count("1") - 1
        return httpx.Response(200, json=self._pages(walk, params["page"]))


def _twice(walk: int, number: str) -> dict[str, Any]:
    return {"1": {"ids": ["a", "b"], "next": "2"}, "2": {"ids": ["c"], "next": None}}[number]


def _repeated(walk: int, number: str) -> dict[str, Any]:
    return {"1": {"ids": ["a", "b"], "next": "2"}, "2": {"ids": ["b"], "next": None}}[number]


def _reordered(walk: int, number: str) -> dict[str, Any]:
    first = ["a", "b"] if walk == 0 else ["b", "a"]
    return {"1": {"ids": first, "next": "2"}, "2": {"ids": ["c"], "next": None}}[number]


def _endless(walk: int, number: str) -> dict[str, Any]:
    return {"ids": [f"n{number}"], "next": str(int(number) + 1)}


@pytest.mark.parametrize(
    ("pages", "expected", "listed"),
    [
        (_twice, ("proven", ""), ["1", "2", "1", "2"]),
        (_repeated, ("failed", "live:duplicate_id"), ["1", "2"]),
        (_reordered, ("failed", "live:unstable_ids"), ["1", "2", "1", "2"]),
        # A listing that never ends is read LIVE_PAGES pages a walk.
        (_endless, ("proven", ""), ["1", "2", "1", "2"]),
    ],
)
async def test_the_live_listing_check_reads_two_pages_twice(
    tmp_path: Path,
    pages: Callable[[int, str], dict[str, Any]],
    expected: tuple[str, str],
    listed: list[str],
) -> None:
    """Fails when a listing proven on its recording is not walked live, a live failure
    does not fail the word `live:<rule>`, or a live walk reads past LIVE_PAGES pages."""
    _items_recording(tmp_path / "fixtures")
    now = _Now(pages)
    result = await qualified(_items_subject(tmp_path / "fixtures", ["listing"], now=now), "live")
    assert outcome(result, "listing") == expected
    assert now.listed == listed


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (200, ("proven", "")),
        (404, ("failed", "live:listed_gone")),
        (429, ("failed", "live:reader:rate_limited")),
    ],
)
async def test_the_live_removal_check_probes_one_listed_document(
    tmp_path: Path, status: int, expected: tuple[str, str]
) -> None:
    """Fails when the removal evidence proven on its recording passes live although the
    upstream answers a document it lists now gone, or answers the probe with no evidence
    at all (a rate limit the reader raises), or the live check probes more than
    LIVE_PROBES documents."""
    _items_recording(
        tmp_path / "fixtures",
        {"1": {"ids": ["a", "b", "c"], "next": None}},
        after={"1": {"ids": ["a"], "next": "2"}, "2": {"ids": ["b"], "next": None}},
        documents={"a": "text a", "c": None},
        deleted="c",
        unchanged=["a"],
    )
    offline = await qualified(_items_subject(tmp_path / "fixtures", ["removal_evidence"]))
    assert outcome(offline, "removal_evidence") == ("proven", "")
    now = _Now(_twice, {"a": status})
    subject = _items_subject(tmp_path / "fixtures", ["removal_evidence"], now=now)
    result = await qualified(subject, "live")
    assert outcome(result, "removal_evidence") == expected
    assert (now.listed, now.looked_up) == (["1"], ["a"])


def test_the_wire_report_keeps_within_the_ops_bounds() -> None:
    result = CapabilityResult(
        spec_digest="f" * 64,
        stage="live",
        api_version="v2 (beta)",
        results=(WordResult("listing", "failed", "live:Upstream said: " + "x" * 80, "a b"),),
        checks=(CheckResult("mcp_conformance", "failed", "Server said: " + "y" * 80),),
        ran_at=RAN_AT,
    )
    wire = result.wire()
    (word,) = wire["results"]
    assert word["reason"] == ("live:_pstream_said:_" + "x" * 80)[:64]
    assert wire["checks"][0]["reason"] == ("_erver_said:_" + "y" * 80)[:64]
    assert (word["fixture"], wire["api_version"]) == ("a_b", "v2__beta_")
    assert wire["ran_at"] == "2026-03-10T12:00:00+00:00"
