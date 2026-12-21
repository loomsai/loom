"""The sources a search's coverage lists (`coverage_sources`): one read per namespace for
the cache's life, joined by a search that misses the cache while it runs, a failed or
overfull read kept nowhere and answered as unread, an overfull read not sent again for
the same namespaces, a failed read logged once, a mirrored source listed only to a
request that searches its mirror, a search answered as unread once its grace is out
while the read runs on to fill the cache, and the live source ids answered by the same
read."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import utc_now
from server.knowledge.app import coverage_sources
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import sources as store
from server.observability import degradations
from server.settings import settings

# The module's own read: the unit conftest swaps it for one that finds no source.
REAL_READ = coverage_sources._read
ORG = "acme"


def _src(name: str, namespace: str = "team", **changes: Any) -> KnowledgeSource:
    return KnowledgeSource(
        org=ORG, namespace=namespace, name=name, kind="web", source_id=f"id-{name}", **changes
    )


class _Store:
    """The two store reads `_read` makes, counted."""

    def __init__(self, sources: list[KnowledgeSource], states: dict[str, str]) -> None:
        self.sources = sources
        self.states = states
        self.calls: list[str] = []
        self.fail: Exception | None = None
        self.limits: list[int] = []

    async def coverage_sources_in(
        self, org: str, namespaces: list[str], *, limit: int
    ) -> list[KnowledgeSource]:
        self.calls.append("sources")
        self.limits.append(limit)
        if self.fail is not None:
            raise self.fail
        return [s for s in self.sources if s.namespace in namespaces][:limit]

    async def read_states_of(
        self, org: str, sources: dict[tuple[str, str], str]
    ) -> dict[tuple[str, str], dict[str, str]]:
        self.calls.append("states")
        return {
            (ns, name): {"state_value": "", "detail": self.states[name]}
            for ns, name in sources
            if name in self.states
        }


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> _Store:
    synced = json.dumps({"status": "ok", "last_synced_at": utc_now().isoformat()})
    old = (utc_now() - timedelta(days=30)).isoformat()
    held = _Store(
        [_src("wiki"), _src("archive"), _src("drive", access=MIRRORED_ACCESS), _src("x", "ops")],
        {
            "wiki": synced,
            "archive": json.dumps({"status": "ok", "last_synced_at": old}),
            "drive": synced,
        },
    )
    monkeypatch.setattr(coverage_sources, "_read", REAL_READ)
    monkeypatch.setattr(store, "coverage_sources_in", held.coverage_sources_in)
    monkeypatch.setattr(store, "read_states_of", held.read_states_of)
    return held


async def test_sources_list_not_current_first_then_by_name(fake: _Store) -> None:
    got = await coverage_sources.coverage_sources(ORG, ["team"])
    assert isinstance(got, list)
    assert [(s.name, s.state) for s in got] == [("archive", "behind"), ("wiki", "current")]


async def test_a_warm_cache_reads_nothing(fake: _Store) -> None:
    await coverage_sources.coverage_sources(ORG, ["team", "ops"])
    assert fake.calls == ["sources", "states"]
    again = await coverage_sources.coverage_sources(ORG, ["team", "ops"])
    assert fake.calls == ["sources", "states"]
    assert [s.name for s in again] == ["archive", "x", "wiki"]  # type: ignore[union-attr]


async def test_a_namespace_with_no_source_is_kept_too(fake: _Store) -> None:
    assert await coverage_sources.coverage_sources(ORG, ["empty"]) == []
    assert await coverage_sources.coverage_sources(ORG, ["empty"]) == []
    assert fake.calls == ["sources"]


async def test_a_source_is_judged_when_read_and_kept_judged(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache keeps the judged sources, not their rows: a changed interval applies at
    the next read, once the namespace's entry is gone."""
    await coverage_sources.coverage_sources(ORG, ["team"])
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", 86_400 * 30)
    kept = await coverage_sources.coverage_sources(ORG, ["team"])
    assert {s.name: s.state for s in kept} == {"archive": "behind", "wiki": "current"}  # type: ignore[union-attr]
    coverage_sources._cache.clear()
    got = await coverage_sources.coverage_sources(ORG, ["team"])
    assert {s.name: s.state for s in got} == {"archive": "current", "wiki": "current"}  # type: ignore[union-attr]
    assert fake.calls == ["sources", "states", "sources", "states"]


async def test_a_state_that_is_no_json_object_reads_unknown(fake: _Store) -> None:
    """An empty state says nothing either: it reads as one that cannot be read."""
    for broken in ("not json", "[1, 2]", "{", "{}", ""):
        coverage_sources._cache.clear()
        fake.states["wiki"] = broken
        got = await coverage_sources.coverage_sources(ORG, ["team"])
        assert ("wiki", "unknown", None) in [(s.name, s.state, s.last_synced_at) for s in got]  # type: ignore[union-attr]


async def test_the_cache_lives_as_long_as_the_runtime_refresh(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "runtime_overrides_refresh_seconds", 7)
    assert coverage_sources._cache.ttl_s == 7


async def test_a_failed_read_answers_unread_and_keeps_nothing(fake: _Store) -> None:
    fake.fail = ConnectionError("store down")
    degradations.begin()
    got = await coverage_sources.coverage_sources(ORG, ["team"])
    assert isinstance(got, coverage_sources.SourcesUnread)
    assert any("coverage_sources_unread" in n for n in degradations.current())
    fake.fail = None
    got = await coverage_sources.coverage_sources(ORG, ["team"])
    assert isinstance(got, list) and len(got) == 2
    assert fake.calls == ["sources", "sources", "states"]


async def test_a_read_past_its_bound_answers_unread_and_keeps_only_that(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read asks for one source past the bound; finding it fails the read whole, so no
    namespace's list is cut short and none of it is kept. The outcome is kept for the set
    of namespaces read: the same search answers unread without sending the read again,
    and a search over another set reads. Fails when every search past the bound reads."""
    monkeypatch.setattr(coverage_sources, "SOURCE_READ_ROWS", 2)
    degradations.begin()
    got = await coverage_sources.coverage_sources(ORG, ["team"])
    assert isinstance(got, coverage_sources.SourcesUnread)
    assert isinstance(got.error, coverage_sources.SourcesOverBound)
    assert fake.limits == [3] and fake.calls == ["sources"]
    assert any("coverage_sources_unread" in n for n in degradations.current())
    again = await coverage_sources.coverage_sources(ORG, ["team"])
    assert isinstance(again, coverage_sources.SourcesUnread) and fake.calls == ["sources"]
    assert [s.name for s in await coverage_sources.coverage_sources(ORG, ["ops"])] == ["x"]  # type: ignore[union-attr]
    coverage_sources._over_bound.clear()
    monkeypatch.setattr(coverage_sources, "SOURCE_READ_ROWS", 3)
    got = await coverage_sources.coverage_sources(ORG, ["team"])
    assert isinstance(got, list) and len(got) == 2


async def test_a_failed_read_is_logged_once_however_many_searches_wait_for_it(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Two searches that share one failed read log it once; fails when each search
    logs the read's error."""
    release = asyncio.Event()

    async def failing(org: str, namespaces: list[str], *, limit: int) -> list[KnowledgeSource]:
        await release.wait()
        raise ConnectionError("store down")

    monkeypatch.setattr(store, "coverage_sources_in", failing)
    searches = [
        asyncio.ensure_future(coverage_sources.coverage_sources(ORG, ["team"])) for _ in range(2)
    ]
    await asyncio.sleep(0)
    release.set()
    with caplog.at_level("WARNING", logger=coverage_sources.__name__):
        got = await asyncio.gather(*searches)
        await asyncio.sleep(0)
    assert all(isinstance(g, coverage_sources.SourcesUnread) for g in got)
    logged = [r.getMessage() for r in caplog.records if r.name == coverage_sources.__name__]
    assert logged == [f"coverage sources unread for org {ORG}: ConnectionError"]


async def test_a_mirrored_source_is_listed_only_when_the_caller_reads_it(fake: _Store) -> None:
    unlisted = await coverage_sources.coverage_sources(ORG, ["team"])
    assert "drive" not in {s.name for s in unlisted}  # type: ignore[union-attr]
    listed = await coverage_sources.coverage_sources(
        ORG, ["team"], mirrors={("mirror-1", "id-drive"): "team"}
    )
    assert "drive" in {s.name for s in listed}  # type: ignore[union-attr]
    elsewhere = await coverage_sources.coverage_sources(
        ORG, ["team"], mirrors={("mirror-1", "id-drive"): "ops"}
    )
    assert "drive" not in {s.name for s in elsewhere}  # type: ignore[union-attr]


async def test_a_reserved_namespace_holds_no_source(fake: _Store) -> None:
    assert await coverage_sources.coverage_sources(ORG, ["acl-" + "0" * 24]) == []
    assert fake.calls == []


async def test_beside_answers_the_work_and_the_sources(fake: _Store) -> None:
    async def work() -> str:
        return "found"

    found, sources = await coverage_sources.beside(work(), ORG, ["team"])
    assert found == "found"
    assert [s.name for s in sources] == ["archive", "wiki"]  # type: ignore[union-attr]


async def test_a_search_that_misses_the_cache_joins_the_read_in_flight(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two searches of one namespace at once send one read: the second joins the first."""
    release = asyncio.Event()
    sources_in = fake.coverage_sources_in

    async def held(org: str, namespaces: list[str], *, limit: int) -> list[KnowledgeSource]:
        await release.wait()
        return await sources_in(org, namespaces, limit=limit)

    monkeypatch.setattr(store, "coverage_sources_in", held)
    first = asyncio.ensure_future(coverage_sources.coverage_sources(ORG, ["team"]))
    second = asyncio.ensure_future(coverage_sources.coverage_sources(ORG, ["team", "ops"]))
    await asyncio.sleep(0)
    release.set()
    got = await asyncio.gather(first, second)
    assert [s.name for s in got[0]] == ["archive", "wiki"]  # type: ignore[union-attr]
    assert [s.name for s in got[1]] == ["archive", "x", "wiki"]  # type: ignore[union-attr]
    # One read for "team", which the second search joined, and one for "ops" alone.
    assert sorted(fake.calls) == ["sources", "sources", "states", "states"]
    assert coverage_sources._reads.in_flight() == set()


async def test_live_sources_share_the_coverage_read(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a search's archive labels read the sources again beside its coverage:
    `live_sources` joins the read in flight and answers from the kept listing, every
    source by name and id, mirrored ones included, and a read past the bound raises."""
    release = asyncio.Event()
    sources_in = fake.coverage_sources_in

    async def held(org: str, namespaces: list[str], *, limit: int) -> list[KnowledgeSource]:
        await release.wait()
        return await sources_in(org, namespaces, limit=limit)

    monkeypatch.setattr(store, "coverage_sources_in", held)
    covered = asyncio.ensure_future(coverage_sources.coverage_sources(ORG, ["team"]))
    live = asyncio.ensure_future(coverage_sources.live_sources(ORG, ["team", "acl-" + "0" * 24]))
    await asyncio.sleep(0)
    release.set()
    await covered
    names = {("team", n): f"id-{n}" for n in ("wiki", "archive", "drive")}
    assert await live == names
    assert await coverage_sources.live_sources(ORG, ["team"]) == names
    assert fake.calls == ["sources", "states"]
    monkeypatch.setattr(coverage_sources, "SOURCE_READ_ROWS", 0)
    with pytest.raises(coverage_sources.SourcesOverBound):
        await coverage_sources.live_sources(ORG, ["ops"])


async def test_a_read_is_tagged_with_the_request_that_started_it_and_charged_to_the_org(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import ch
    from server.core.logging_config import request_id_var

    seen: list[tuple[str, str]] = []
    sources_in = fake.coverage_sources_in

    async def tagged(org: str, namespaces: list[str], *, limit: int) -> list[KnowledgeSource]:
        seen.append((ch.current_query_tag(), ch.quota_key_var.get()))
        return await sources_in(org, namespaces, limit=limit)

    monkeypatch.setattr(store, "coverage_sources_in", tagged)
    token = request_id_var.set("req-7")
    try:
        await coverage_sources.coverage_sources(ORG, ["team"])
    finally:
        request_id_var.reset(token)
    assert seen == [("knowledge.coverage_sources req-7", f"{ORG}:")]


async def test_beside_answers_the_work_error_and_the_read_still_fills_the_cache(
    fake: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A search that fails stops waiting for the state read, which runs on: the next
    search reads nothing."""
    started, release = asyncio.Event(), asyncio.Event()
    sources_in = fake.coverage_sources_in

    async def held(org: str, namespaces: list[str], *, limit: int) -> list[KnowledgeSource]:
        started.set()
        await release.wait()
        return await sources_in(org, namespaces, limit=limit)

    async def failing() -> None:
        await started.wait()
        raise RuntimeError("search failed")

    monkeypatch.setattr(store, "coverage_sources_in", held)
    with pytest.raises(RuntimeError, match="search failed"):
        await coverage_sources.beside(failing(), ORG, ["team"])
    release.set()
    await asyncio.gather(*coverage_sources._reads.in_flight())
    got = await coverage_sources.coverage_sources(ORG, ["team"])
    assert [s.name for s in got] == ["archive", "wiki"]  # type: ignore[union-attr]
    assert fake.calls == ["sources", "states"]


async def test_beside_answers_unread_once_the_grace_after_the_work_is_out(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A state read still running `GRACE_S` after the search answered leaves the search
    answered with the sources unread, inside the grace; the read runs on and fills the
    cache, so a registry slower than every search still answers the next one."""
    release = asyncio.Event()
    sources_in = fake.coverage_sources_in

    async def slow(org: str, namespaces: list[str], *, limit: int) -> list[KnowledgeSource]:
        await release.wait()
        return await sources_in(org, namespaces, limit=limit)

    async def work() -> str:
        return "found"

    monkeypatch.setattr(store, "coverage_sources_in", slow)
    monkeypatch.setattr(coverage_sources, "GRACE_S", 0.01)
    degradations.begin()
    loop = asyncio.get_running_loop()
    began = loop.time()
    with caplog.at_level("WARNING", logger=coverage_sources.__name__):
        found, sources = await coverage_sources.beside(work(), ORG, ["team"])
    assert loop.time() - began < 1
    assert found == "found" and isinstance(sources, coverage_sources.SourcesUnread)
    assert isinstance(sources.error, TimeoutError)
    assert any("coverage_sources_unread" in n for n in degradations.current())
    # A read still running is no failure.
    assert not [r for r in caplog.records if r.name == coverage_sources.__name__]
    release.set()
    await asyncio.gather(*coverage_sources._reads.in_flight())
    _, again = await coverage_sources.beside(work(), ORG, ["team"])
    assert [s.name for s in again] == ["archive", "wiki"]  # type: ignore[union-attr]
    assert fake.calls == ["sources", "states"]


@pytest.mark.parametrize("left", [0.0, -1.0])
async def test_beside_waits_no_longer_than_the_callers_deadline(
    fake: _Store, monkeypatch: pytest.MonkeyPatch, left: float
) -> None:
    """A search that answers nearer its deadline than the grace answers its sources
    unread at once, so the state read never costs it its section; states the cache
    held while the search ran are still served. Fails when the wait outlasts the
    deadline the caller gives."""
    release = asyncio.Event()
    sources_in = fake.coverage_sources_in

    async def slow(org: str, namespaces: list[str], *, limit: int) -> list[KnowledgeSource]:
        await release.wait()
        return await sources_in(org, namespaces, limit=limit)

    async def work() -> str:
        await asyncio.sleep(0)  # a search reads a store: the cached states answer meanwhile
        return "found"

    monkeypatch.setattr(store, "coverage_sources_in", slow)
    monkeypatch.setattr(coverage_sources, "GRACE_S", 30.0)
    loop = asyncio.get_running_loop()
    began = loop.time()
    found, sources = await coverage_sources.beside(work(), ORG, ["team"], left=lambda: left)
    assert loop.time() - began < 1
    assert found == "found" and isinstance(sources, coverage_sources.SourcesUnread)
    release.set()
    await asyncio.gather(*coverage_sources._reads.in_flight())
    _, warm = await coverage_sources.beside(work(), ORG, ["team"], left=lambda: left)
    assert [s.name for s in warm] == ["archive", "wiki"]  # type: ignore[union-attr]


async def test_a_verified_source_is_read_again_once_forgotten(fake: _Store) -> None:
    """A worker turn that verifies its source drops the namespace's judged sources
    (`forget`): fails when the next search answers from the cache."""
    await coverage_sources.coverage_sources(ORG, ["team"])
    coverage_sources.forget(ORG, "team")
    await coverage_sources.coverage_sources(ORG, ["team"])
    assert fake.calls == ["sources", "states", "sources", "states"]
