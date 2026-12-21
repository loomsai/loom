"""A turn the server asks to qualify: the harness runs on the bound profile before the
listing, and the turn's last commit carries its report. A server that does not store
reports is sent none, and a harness that fails costs the turn nothing. The live checks
are steps of the turn's share, and what ends a turn at a step (an upstream rate limit, a
stop, a lost claim) ends it at a live check's too."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import jsonschema
import pytest
from conformance_fakes import PAIRS, TABLE_PAIRS, block, profile_document
from loom_source_worker import sync, sync_main
from loom_source_worker.conformance.fake_upstream import Faults, Recorded
from loom_source_worker.conformance.harness import Subject
from loom_source_worker.conformance.spec import Conformance
from loom_source_worker.loom_client import ClaimLost
from loom_source_worker.readers.table import TableSource
from loom_source_worker.service_backend import ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import SourceReader
from table_fakes import START_MS, Row, Table, secret
from test_conformance_words import credentialed, credentialed_profile
from turn_fakes import Loom, Pages

_FEATURES = ["budget_reservations", "contract_v2"]
_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())
_COMMIT = jsonschema.Draft202012Validator(_WIRE["knowledge.source.worker.commit"]["input"])
_FIRST = {"stage": "live", "reason": "first"}


@pytest.fixture(autouse=True)
def _no_line_yet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sync, "_unavailable_logged_at", None)
    monkeypatch.setattr(sync, "_claim_failed_logged_at", {})


def _backend(tmp_path: Path, *, claims: bool = True) -> tuple[ServiceBackend, str]:
    """A pages profile read on a service credential, whose block claims `service_auth`
    on read-only scopes when `claims`."""
    token = tmp_path / "upstream-token"
    token.write_text("a-token")
    document: dict[str, Any] = {
        "reader": "pages",
        "documents": {"a": "text a", "b": "text b"},
        "origin": "https://wiki.example.com",
        "credential_file": str(token),
    }
    if claims:
        document["conformance"] = block(PAIRS / "service_auth" / "meets")
    profile = parse_profile(json.dumps(document).encode())
    return ServiceBackend([profile], readers={"pages": Pages}), profile.digest


async def _turn(
    loom: Loom,
    backend: ServiceBackend,
    digest: str,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> TurnReport:
    try:
        return await run_turn(
            loom,
            backend,
            readers=[loom.reader],
            digests=[digest],
            limits=SyncLimits(),
            now=asyncio.get_running_loop().time,
            sleep=sleep,
        )
    finally:
        await backend.aclose()


def _words(report: dict[str, Any]) -> dict[str, tuple[str, str]]:
    return {r["word"]: (r["outcome"], r["reason"]) for r in report["results"]}


async def test_the_last_commit_carries_the_report_of_the_bound_spec(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    backend, digest = _backend(tmp_path)
    loom = Loom(digest=digest)
    loom.features, loom.qualify = _FEATURES, _FIRST
    with caplog.at_level(logging.INFO, logger="loom_source_worker"):
        assert (await _turn(loom, backend, digest)).outcome == "done"
    *earlier, last = loom.sent("commit")
    assert earlier and not any("qualification" in commit for commit in earlier)
    report = last["qualification"]
    _COMMIT.validate({**last, "org": "acme"})
    assert (report["spec_digest"], report["stage"]) == (digest, "live")
    assert _words(report)["service_auth"] == ("proven", "")
    assert _words(report)["listing"] == ("not_claimed", "")
    assert [put["document_id"] for put in loom.sent("put")] == ["a", "b"]
    assert "source qualification: source='team/wiki' status=stored" in caplog.text


async def test_a_table_profile_qualifies_on_its_recording_and_then_its_table(
    tmp_path: Path,
) -> None:
    """Fails when a turn of a `table` source cannot read its recording as the source the
    turn binds (its namespace and item), or its live checks do not read the table."""
    document = profile_document(
        TABLE_PAIRS / "meets", password_file=secret(tmp_path / "password", "table-password")
    )
    profile = parse_profile(json.dumps(document).encode())
    # The table the recording was made of: its rows in the turn's item, `space`.
    table = Table(
        [
            Row(f"doc-{n}", START_MS + n * 1000, body=f"Text {n}.", container="space")
            for n in (1, 2, 3)
        ]
    )
    live = partial(TableSource, transport=table, resolve=table.resolve)
    backend = ServiceBackend([profile], readers={"table": live})
    loom = Loom(reader="table", digest=profile.digest)
    loom.features, loom.qualify = _FEATURES, _FIRST
    assert (await _turn(loom, backend, profile.digest)).outcome == "done"
    report = loom.sent("commit")[-1]["qualification"]
    assert report["spec_digest"] == profile.digest
    words = _words(report)
    assert (words["listing"], words["complete_enumeration"]) == (("proven", ""), ("proven", ""))
    # The live listing read the table twice, two pages each, before the turn's own listing.
    assert table.kinds()[:6] == ["readonly", "listing", "listing"] * 2
    assert [put["document_id"] for put in loom.sent("put")] == ["doc-1", "doc-2", "doc-3"]


class _ServerBefore(Loom):
    """A server of the release before: it drops the commit's report and answers no
    `qualification`."""

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        answer = await super().commit(arguments)
        answer.pop("qualification", None)
        return answer


async def test_a_report_the_server_drops_is_logged_ignored(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    backend, digest = _backend(tmp_path)
    loom = _ServerBefore(digest=digest)
    loom.features, loom.qualify = _FEATURES, _FIRST
    with caplog.at_level(logging.INFO, logger="loom_source_worker"):
        assert (await _turn(loom, backend, digest)).outcome == "done"
    assert "qualification" in loom.sent("commit")[-1]
    assert "source qualification: source='team/wiki' status=ignored" in caplog.text


@pytest.mark.parametrize(
    ("features", "qualify"),
    [(["budget_reservations"], _FIRST), (None, _FIRST), (_FEATURES, None)],
)
async def test_no_report_without_the_contract_or_the_request(
    tmp_path: Path, features: list[str] | None, qualify: dict[str, Any] | None
) -> None:
    backend, digest = _backend(tmp_path)
    loom = Loom(digest=digest)
    loom.features, loom.qualify = features, qualify
    assert (await _turn(loom, backend, digest)).outcome == "done"
    assert not any("qualification" in commit for commit in loom.sent("commit"))


async def test_a_spec_that_claims_no_word_sends_no_report(tmp_path: Path) -> None:
    backend, digest = _backend(tmp_path, claims=False)
    loom = Loom(digest=digest)
    loom.features, loom.qualify = _FEATURES, _FIRST
    assert (await _turn(loom, backend, digest)).outcome == "done"
    assert not any("qualification" in commit for commit in loom.sent("commit"))


async def test_a_harness_that_raises_fails_each_claimed_word_and_the_turn_goes_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def broken(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("the harness broke")

    monkeypatch.setattr(sync.harness, "qualify", broken)
    backend, digest = _backend(tmp_path)
    loom = Loom(digest=digest)
    loom.features, loom.qualify = _FEATURES, {"stage": "live", "reason": "retry"}
    assert (await _turn(loom, backend, digest)).outcome == "done"
    report = loom.sent("commit")[-1]["qualification"]
    assert _words(report)["service_auth"] == ("failed", "harness_error")
    assert [put["document_id"] for put in loom.sent("put")] == ["a", "b"]


class _Shares(Loom):
    """A server that answers each turn a share of one upstream step a second, for an
    hour."""

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        answer = await super().claim(readers, digests)
        if answer["status"] == "claimed":
            answer["budget"] = {"rps": 1.0, "ends_in_s": 3600}
        return answer


async def test_each_live_check_call_waits_for_a_step_of_the_turns_share(tmp_path: Path) -> None:
    """Fails when a live check calls the upstream without waiting for the turn's share, as
    the turn's own listing and fetches do: every request is then a step, and each after
    the first waits one interval of the share."""
    waits: list[float] = []
    # For each request the upstream answered, how many waits of the share came before it.
    paced: list[int] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)

    def origin(request: httpx.Request) -> httpx.Response:
        paced.append(len(waits))
        page = {"1": {"ids": ["a", "b"], "next": "2"}, "2": {"ids": ["c"], "next": None}}
        if request.url.path == "/items":
            return httpx.Response(200, json=page[request.url.params["page"]])
        return httpx.Response(200, text="text " + request.url.params["id"])

    profile = credentialed_profile(tmp_path, origin)
    loom = _Shares(reader="items", digest=profile.digest)
    loom.features, loom.qualify = _FEATURES, _FIRST
    report = await _turn(loom, credentialed(profile), profile.digest, sleep)
    assert (report.outcome, report.error) == ("done", "")
    words = _words(loom.sent("commit")[-1]["qualification"])
    assert (words["listing"], words["removal_evidence"]) == (("proven", ""), ("proven", ""))
    # Two live walks of two pages and a walk of one page with a lookup, then the turn's
    # own two pages and three fetches.
    assert paced == list(range(11))
    assert [put["document_id"] for put in loom.sent("put")] == ["a", "b", "c"]


async def test_a_rate_limit_a_live_check_met_ends_the_turn_with_the_report(
    tmp_path: Path,
) -> None:
    """Fails when the turn lists its upstream after a live check met its rate limit, a
    later live check asks the upstream again, or the answer and the report miss the last
    commit."""
    sent: list[str] = []

    def origin(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(429, headers={"Retry-After": "30"})

    profile = credentialed_profile(tmp_path, origin)
    loom = _Shares(reader="items", digest=profile.digest)
    loom.features, loom.qualify = _FEATURES, _FIRST
    report = await _turn(loom, credentialed(profile), profile.digest)
    assert (report.outcome, report.error) == ("done", "rate_limited")
    assert sent == ["https://items.example.com/items?page=1"]
    last = loom.sent("commit")[-1]
    assert last["rate_limit_answers"] == [{"status": 429, "headers": {"retry-after": "30"}}]
    words = _words(last["qualification"])
    assert words["listing"] == words["removal_evidence"] == ("failed", "live:reader:rate_limited")
    assert not loom.sent("put")


async def test_a_stop_a_live_check_met_ends_the_turn_with_no_other_request(
    tmp_path: Path,
) -> None:
    """Fails when a live check calls the upstream again after the process was told to stop
    at a step, or the turn sends Loom another op: a stop ends the turn at the step that met
    it, as at any other."""
    stop = asyncio.Event()
    sent: list[str] = []
    loop = asyncio.get_running_loop()
    passed = 0.0

    def now() -> float:
        return loop.time() + passed

    async def sleep(seconds: float) -> None:
        # The wait runs its length, and the stop ends it as the process's own does.
        nonlocal passed
        passed += seconds
        await sync_main._sit_out(stop, 0)

    def origin(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        stop.set()
        return httpx.Response(200, json={"ids": ["a", "b"], "next": "2"})

    profile = credentialed_profile(tmp_path, origin)
    served = _Shares(reader="items", digest=profile.digest)
    served.features, served.qualify = _FEATURES, _FIRST
    backend = credentialed(profile)
    try:
        with pytest.raises(sync_main._Stopped):
            await run_turn(
                sync_main._UntilStopped(served, stop),
                backend,
                readers=[served.reader],
                digests=[profile.digest],
                limits=SyncLimits(),
                now=now,
                sleep=sleep,
            )
    finally:
        await backend.aclose()
    # The stop met the live listing's second step; once that step's wait passed, the
    # removal check would have gone at once.
    assert sent == ["https://items.example.com/items?page=1"]
    assert [name for name, _ in served.ops] == ["claim"]


class _Lost(Loom):
    """A server whose share of a turn is due for renewal at once, and that answers the
    renewal `CLAIM_LOST`: the source is no longer this turn's."""

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        answer = await super().claim(readers, digests)
        if answer["status"] == "claimed":
            answer["budget"] = {"rps": 1.0, "ends_in_s": 0}
        return answer

    async def renew(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("renew", arguments)
        raise ClaimLost("CLAIM_LOST")


async def test_a_claim_lost_at_a_live_check_ends_the_turn_lost(tmp_path: Path) -> None:
    """Fails when the live checks renew a share again after its claim was lost, call the
    upstream, or the turn sends Loom another op."""
    sent: list[str] = []

    def origin(request: httpx.Request) -> httpx.Response:
        sent.append(str(request.url))
        return httpx.Response(200, json={"ids": ["a"], "next": None})

    profile = credentialed_profile(tmp_path, origin)
    loom = _Lost(reader="items", digest=profile.digest)
    loom.features, loom.qualify = _FEATURES, _FIRST
    assert (await _turn(loom, credentialed(profile), profile.digest)).outcome == "lost"
    assert not sent
    assert [name for name, _ in loom.ops] == ["claim", "renew"]


class _Counted:
    """A live operation whose run answers the upstream it was given."""

    name, deadline_s, golden, result_schema = "page_count", 5.0, {"collection": "c"}, None

    def binding_read_only(self) -> bool:
        return True

    async def run(
        self, params: Mapping[str, Any], *, upstream: Recorded | None, deadline: float
    ) -> Recorded | None:
        return upstream


async def _no_reader(upstream: Recorded | None, faults: Faults) -> SourceReader:
    raise AssertionError("the live operations read through no reader")


async def test_a_live_operation_run_on_the_upstream_waits_for_a_step_of_the_turns_share() -> None:
    """Fails when a live operation's run against the upstream itself does not wait for a
    step of the turn's share, as a live reader's call does, or when its run on a
    recording does."""
    steps: list[None] = []

    async def step() -> None:
        steps.append(None)

    subject = Subject(
        spec_digest="a" * 64,
        conformance=Conformance(words=("live_ops",)),
        make_reader=_no_reader,
        credential_mode="connected",
        live_ops=(_Counted(),),
    )
    (paced,) = sync._Live(step).subject(subject).live_ops
    assert (paced.name, paced.binding_read_only()) == ("page_count", True)
    assert await paced.run(paced.golden, upstream=None, deadline=0.0) is None
    assert steps == [None]
    recorded = Recorded()
    assert await paced.run(paced.golden, upstream=recorded, deadline=0.0) is recorded
    assert steps == [None]
