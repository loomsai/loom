"""The follow leg of the `ontology_code_refs` worker: it lists the configured repositories
this host owns that hold a live ref row or an owed item, starting one further on each
pass; it takes each lease without waiting, leaves a busy or erased repository alone, and
runs one slice under it in a fixed order, each step stopping at the slice's end; a
repository released with work left is taken again no sooner than `REPO_YIELD_S` later;
`code.refresh` runs one slice when the worker is on; and with nothing to follow a pass is
the two enumerations."""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import ingest
from server.core import leases
from server.identity.app import ontology_refs, ontology_refs_follow
from server.identity.app import ontology_refs_pass as refs_pass
from server.identity.app.ontology_refs_pass import RefsResult
from tests.unit.clock_fake import ManualClock
from tests.unit.ontology_refs_fake import ORG, RefsTable

REPOS = [(ORG, "code-a"), (ORG, "code-b"), (ORG, "code-c")]


class _Plane:
    """The pass's world: the repositories listed and configured, the shards this host
    owns, the leases held elsewhere, the erasures under way, and what each slice did."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> None:
        self.clock = clock
        self.listed: list[tuple[str, str]] = list(REPOS)
        self.owed: set[tuple[str, str]] = set()
        self.configured = {c for _, c in REPOS}
        self.owned: set[str] | None = None  # None: every repository
        self.live = {c for _, c in REPOS}
        self.live_reads: list[str] = []  # the code namespaces asked whether they hold a row
        self.refused: list[str] | None = []
        self.busy: set[str] = set()
        self.erased: set[str] = set()
        self.waits: list[float] = []
        self.steps: list[tuple[str, str, float]] = []  # (step, code namespace, until)
        self.slices: list[tuple[str, float]] = []  # (code namespace, when it was taken)
        self.left: dict[str, int] = {}  # code namespace -> slices that still leave work
        self.slice_s = 0.0  # what one slice takes of the clock
        seam = SimpleNamespace(monotonic=clock.monotonic)
        monkeypatch.setattr(refs_pass, "time", seam)
        monkeypatch.setattr(refs_pass, "asyncio", SimpleNamespace(sleep=clock.async_sleep))
        monkeypatch.setattr(refs_pass, "registry_unread", lambda: False)
        monkeypatch.setattr(refs_pass, "repo_for_namespace", lambda _o, c: c in self.configured)
        monkeypatch.setattr(refs_pass.org_registry, "work_refused", self._refused)
        monkeypatch.setattr(refs_pass.org_registry, "takes_work", lambda o, r: o not in r)
        monkeypatch.setattr(refs_pass.shards, "owned_namespaces", self._owned)
        monkeypatch.setattr(refs_pass.store, "code_namespaces", self._listed)
        monkeypatch.setattr(refs_pass.store, "holds_live", self._holds_live)
        monkeypatch.setattr(ontology_refs, "owed_code_namespaces", self._owed)
        monkeypatch.setattr(ontology_refs, "settle_owed_entries", self._settle_owed_entries)
        monkeypatch.setattr(refs_pass.code, "mirror_gap", self._gap)
        monkeypatch.setattr(refs_pass.code, "indexed_head", self._head)
        monkeypatch.setattr(refs_pass.erasing, "being_erased", self._being_erased)
        monkeypatch.setattr(leases, "cluster_lease", self._lease)
        monkeypatch.setattr(refs_pass, "_slice", self._slice)

    async def _refused(self) -> list[str] | None:
        return self.refused

    async def _owned(self, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        return [p for p in pairs if self.owned is None or p[1] in self.owned]

    async def _listed(self, **_: Any) -> list[tuple[str, str]]:
        return list(self.listed)

    async def _holds_live(self, org: str, cns: str, **_: Any) -> bool:
        self.live_reads.append(cns)
        return cns in self.live

    async def _owed(self) -> set[tuple[str, str]]:
        return set(self.owed)

    async def _settle_owed_entries(self, org: str, cns: str, *, until: float) -> int:
        self.steps.append(("owed entries", cns, until))
        return 0

    async def _gap(self, org: str, cns: str) -> str:
        return ""

    async def _head(self, org: str, cns: str) -> str:
        return "h1"

    async def _being_erased(self, org: str, cns: str) -> bool:
        return cns in self.erased

    @contextlib.asynccontextmanager
    async def _lease(self, name: str, *, ttl_s: float, **options: Any) -> AsyncIterator[None]:
        self.waits.append(float(options.get("wait_s", -1)))
        if name in self.busy:
            raise leases.LeaseBusy(name)
        yield None

    async def _slice(self, subject: Any, org: str, cns: str, head: str, files: Any,
                     result: RefsResult, slice_end: float) -> bool:  # fmt: skip
        self.slices.append((cns, self.clock.monotonic()))
        self.steps.append(("slice", cns, slice_end))
        self.clock.advance(self.slice_s)
        left = self.left.get(cns, 0)
        self.left[cns] = max(0, left - 1)
        return left > 0


@pytest.fixture
def clock() -> ManualClock:
    return ManualClock(t=1000.0)


@pytest.fixture
def plane(monkeypatch: pytest.MonkeyPatch, clock: ManualClock) -> _Plane:
    return _Plane(monkeypatch, clock)


async def _pass(plane: _Plane, budget: float = 600.0) -> RefsResult:
    result = RefsResult()
    await refs_pass.follow_all(result, until=plane.clock.monotonic() + budget)
    return result


async def test_every_listed_repository_this_host_follows_gets_a_slice(plane: _Plane) -> None:
    plane.listed = [REPOS[0], REPOS[1]]
    plane.owed = {REPOS[2], (ORG, "code-gone")}  # no row yet: a busy register deferred it
    plane.configured -= {"code-b"}  # no longer configured: its rows stay as last checked
    plane.live -= {"code-c"}
    await _pass(plane)
    assert sorted(c for c, _ in plane.slices) == ["code-a", "code-c"]
    assert set(plane.waits) == {0.0}  # never waits for a lease
    # asked once each, and not for an owed one: it has work whatever its rows
    assert sorted(plane.live_reads) == ["code-a"]


async def test_shards_org_picks_and_an_unread_refusal_list(plane: _Plane) -> None:
    plane.owned = {"code-a"}
    await _pass(plane)
    assert [c for c, _ in plane.slices] == ["code-a"]
    plane.slices.clear()
    plane.refused = [ORG]
    await _pass(plane)
    assert plane.slices == []
    plane.refused = None  # the org registry is unread: the pass picks nothing
    await _pass(plane)
    assert plane.slices == []


async def test_the_start_moves_by_one_each_pass(plane: _Plane) -> None:
    # a budget that serves one repository a pass
    plane.slice_s = 10.0
    for _ in range(3):
        await _pass(plane, budget=5.0)
    assert sorted(c for c, _ in plane.slices) == ["code-a", "code-b", "code-c"]


async def test_a_busy_an_erased_or_an_empty_repository_is_left_alone(plane: _Plane) -> None:
    plane.busy = {refs_pass.lease_name(ORG, "code-a")}
    plane.erased = {"code-b"}
    plane.live = {"code-a", "code-b"}  # code-c: every row tombstoned, a superset listed it
    result = await _pass(plane)
    assert plane.slices == []
    assert sorted(result.skipped) == [f"{ORG}/code-a: busy", f"{ORG}/code-b: being erased"]
    # an erased repository is skipped under its lease: no owed entry is settled there
    assert plane.steps == []


async def test_one_slice_settles_owed_entries_around_the_follow_each_until_its_end(
    plane: _Plane, clock: ManualClock
) -> None:
    plane.listed = [REPOS[0]]
    start = clock.monotonic()
    await _pass(plane)
    end = start + refs_pass.REPO_SLICE_S
    assert plane.steps == [
        ("owed entries", "code-a", end),
        ("slice", "code-a", end),
        ("owed entries", "code-a", end + refs_pass.OWED_TAIL_S),
    ]


async def test_a_slice_ends_with_the_pass_budget(plane: _Plane, clock: ManualClock) -> None:
    plane.listed = [REPOS[0]]
    start = clock.monotonic()
    await _pass(plane, budget=5.0)
    assert plane.steps[1] == ("slice", "code-a", start + 5.0)


async def test_work_left_is_taken_again_no_sooner_than_the_yield(
    plane: _Plane, clock: ManualClock
) -> None:
    plane.listed = [REPOS[0], REPOS[1]]
    plane.left = {"code-a": 2}
    plane.slice_s = 1.0
    result = await _pass(plane, budget=100.0)
    taken = [t for c, t in plane.slices if c == "code-a"]
    assert len(taken) == 3
    # released after each slice of 1 s, taken again REPO_YIELD_S after its release
    assert [b - a for a, b in zip(taken, taken[1:], strict=False)] == [
        1.0 + refs_pass.REPO_YIELD_S
    ] * 2
    assert result.backlog == 2


async def test_code_refresh_follows_a_repository_only_while_the_worker_is_on(
    plane: _Plane, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ontology_code_refs_enabled", False)
    assert await refs_pass.follow_repository(ORG, "code-a") is None
    assert plane.slices == []
    monkeypatch.setattr(settings, "ontology_code_refs_enabled", True)
    plane.live = set()
    assert await refs_pass.follow_repository(ORG, "code-a") is None
    plane.live, plane.live_reads = {"code-a"}, []
    result = await refs_pass.follow_repository(ORG, "code-a")
    assert result is not None and plane.slices[-1][0] == "code-a"
    assert plane.live_reads == ["code-a"]  # one read: the slice does not ask again
    plane.busy = {refs_pass.lease_name(ORG, "code-a")}
    with pytest.raises(leases.LeaseBusy):
        await refs_pass.follow_repository(ORG, "code-a")


async def test_the_refresh_settles_the_vocabulary_refs_with_the_other_legs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[tuple[str, str]] = []

    async def followed(org: str, cns: str) -> None:
        called.append((org, cns))

    async def nothing(*_: Any) -> None:
        return None

    monkeypatch.setattr(refs_pass, "follow_repository", followed)
    monkeypatch.setattr(ingest, "_settle_memory", nothing)
    monkeypatch.setattr(ingest, "_settle_documents", nothing)
    await ingest._settle_links(ORG, "code-a", asyncio.get_running_loop().time() + 60)
    assert called == [(ORG, "code-a")]


async def test_with_no_ref_and_no_owed_item_a_pass_is_two_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table = RefsTable(monkeypatch)
    reads: list[str] = []

    async def owed_items(prefix: str, *, namespace: str) -> dict[str, str]:
        reads.append(prefix)
        return {}

    async def work_refused() -> list[str]:
        return []

    async def lease(*_: Any, **__: Any) -> Any:
        raise AssertionError("no repository is taken")

    monkeypatch.setattr(ontology_refs.code, "worker_cursors", owed_items)
    monkeypatch.setattr(refs_pass, "registry_unread", lambda: False)
    monkeypatch.setattr(refs_pass.org_registry, "work_refused", work_refused)
    monkeypatch.setattr(leases, "cluster_lease", lease)
    await refs_pass.follow_all(RefsResult(), until=float("inf"))
    assert (table.statements, reads) == (1, [ontology_refs.OWED_PREFIX])


def test_the_pass_follows_under_its_own_names() -> None:
    assert refs_pass.lease_name(ORG, "code-a") == "ontology-refs:acme:code-a"
    assert ontology_refs_follow.OntologyRefs.cursor_namespace == "ontology_code_refs"
    assert ontology_refs_follow.MIRROR_LIMITS.changed_files == 5_000
