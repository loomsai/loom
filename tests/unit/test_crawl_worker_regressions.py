"""Native crawl turns retain absence proofs, pass bounds and mirror retry state."""

from __future__ import annotations

import dataclasses
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest

from server.clients import gdrive
from server.knowledge.app import (
    crawl_authority,
    document_removals,
    private_sync,
    source_sync_crawl,
)
from server.knowledge.app import source_sync as sync
from server.knowledge.domain import access_list
from server.knowledge.domain.removals import Decided, listing_digest
from server.knowledge.domain.source_crawl import Expansion, File, Person
from server.knowledge.domain.sources import CUT_TIME, SYNC_WORKER_ACTOR, mirror_uri
from server.knowledge.store import document_removals as removals_store
from server.knowledge.store import documents
from server.memory.domain.provenance import pipeline_actor
from server.settings import settings
from tests.unit.principals import acting_as
from tests.unit.test_connected_source_publication import _MIRROR
from tests.unit.test_crawl_authority import _BOUNDS
from tests.unit.test_crawl_composed_flow import _register, _World
from tests.unit.test_crawl_composed_flow import account as account
from tests.unit.test_crawl_composed_flow import key_view as key_view
from tests.unit.test_crawl_composed_flow import world as world
from tests.unit.test_crawl_worker_observation import _file

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("draw_scope")]


@pytest.fixture(autouse=True)
def _directory_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """The turns read the directory under these tests' small bounds."""
    monkeypatch.setattr(
        settings, "knowledge_crawl_directory_max_response_bytes", _BOUNDS.body_bytes
    )
    monkeypatch.setattr(settings, "knowledge_crawl_directory_max_pages", _BOUNDS.member_pages)
    monkeypatch.setattr(settings, "knowledge_crawl_max_groups", _BOUNDS.groups)


async def _work(
    world: _World, *, left: int = 10, asked: dict[str, Any] | None = None
) -> tuple[sync.TurnResult, sync.Pass]:
    assert world.source is not None
    now = time.monotonic()
    run = sync.Pass(sync.PassBudget(now, now + 20), left)
    with acting_as(None), pipeline_actor(SYNC_WORKER_ACTOR), private_sync.scope():
        result = await source_sync_crawl.turn(
            world.source, {"detail": json.dumps(asked or {})}, run
        )
    return result, run


async def _persist(world: _World, result: sync.TurnResult) -> dict[str, str]:
    assert world.source is not None and result.mirror == _MIRROR
    source = dataclasses.replace(world.source, mirror=_MIRROR)
    authority = await crawl_authority.resolve(
        source, deadline=time.monotonic() + 20, bounds=_BOUNDS
    )
    expansion = await authority.prepare()
    old = await sync.mirror_state(source, _MIRROR)
    with acting_as(None), pipeline_actor(SYNC_WORKER_ACTOR), private_sync.scope():
        async with authority.using(expansion.people), sync.publication_guard(source):
            await sync._write_mirrored_state(source, {}, result, {}, old)
    return await sync.mirror_state(source, _MIRROR)


def _copies(world: _World, monkeypatch: pytest.MonkeyPatch, count: int) -> list[str]:
    assert world.source is not None
    rows = [
        {
            "file_id": "missing-" + str(i),
            "source_uri": mirror_uri(
                "https://docs.google.com/document/d/missing-" + str(i), world.source.source_id
            ),
            "searchable": True,
            "source_revision": "old",
            "access_json": "{}",
        }
        for i in range(count)
    ]

    async def every_copy(org: str, mirror: str, tag: str):
        assert world.source is not None
        assert (org, mirror, tag) == ("team", _MIRROR, "source-id:" + world.source.source_id)
        return rows

    checked: list[str] = []

    async def foreign_document(org: str, namespace: str, uri: str, *, include_superseded: bool):
        assert (org, namespace, include_superseded) == ("team", _MIRROR, False)
        checked.append(uri)
        # Retirement still runs its real ownership validator and preserves a foreign latest row.
        return SimpleNamespace(actor="another-writer", tags=[])

    monkeypatch.setattr(sync.store, "every_copy", every_copy)
    monkeypatch.setattr(documents, "get_one", foreign_document)
    return checked


async def test_missing_page_file_requires_native_positive_absence(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)
    checked = _copies(world, monkeypatch, 1)
    original = world.handle
    lookups: list[str] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com":
            if request.url.path == "/drive/v3/files":
                return httpx.Response(200, json={"files": [], "incompleteSearch": False})
            if request.url.path == "/drive/v3/files/missing-0":
                lookups.append(request.url.path)
                return httpx.Response(200, json=_file("missing-0"))
        return await original(request)

    world.handle = provider
    result, _ = await _work(world)
    assert lookups == ["/drive/v3/files/missing-0"]
    assert result.complete and not result.removed
    assert (
        not checked
    )  # Still reached by the configured docs filter; never considered for deletion.


async def test_a_copy_the_listing_lacks_is_retired_as_the_listing_decided(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the crawl's retirement of a copy its complete listing lacks names another
    mechanism, digests the listing's addresses instead of its file ids, or retires it
    outside the source's publication guard, which `retire_page` takes per document."""
    await _register(world)
    _copies(world, monkeypatch, 1)
    original = world.handle

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/drive/v3/files/missing-0":
            return httpx.Response(404, json={"error": "notFound"})
        return await original(request)  # the listing names one file, `file`

    pages: list[tuple[list[str], str, Decided, Any]] = []

    async def retire_page(
        src: Any,
        uris: Any,
        *,
        cause: str,
        decided: Decided,
        pass_id: str,
        guard: Any,
        out_of_time: Any,
    ) -> set[str]:
        assert not out_of_time()  # the turn ends well inside its authority's deadline
        pages.append((list(uris), cause, decided, guard))
        return set(uris)

    world.handle = provider
    monkeypatch.setattr(sync, "retire_page", retire_page)
    result, _ = await _work(world)
    [(uris, cause, decided, guard)] = pages
    assert len(uris) == 1 and cause == "store_retired" and result.removed == 1
    assert decided == Decided("listing", 1, listing_digest(["file"]))
    assert world.source is not None
    assert guard.func is sync.publication_guard and guard.args[0].name == world.source.name


@pytest.mark.parametrize("left", [0, 1])
async def test_absence_checks_and_retire_attempts_share_the_document_budget(
    world: _World, monkeypatch: pytest.MonkeyPatch, left: int
) -> None:
    await _register(world)
    checked = _copies(world, monkeypatch, 3)
    original = world.handle
    lookups: list[str] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com":
            if request.url.path == "/drive/v3/files":
                return httpx.Response(200, json={"files": []})
            if request.url.path.startswith("/drive/v3/files/missing-"):
                lookups.append(request.url.path)
                return httpx.Response(404, json={"error": "notFound"})
        return await original(request)

    world.handle = provider
    result, run = await _work(world, left=left)
    assert run.left == 0 and result.cut and not result.complete
    assert len(lookups) == len(checked) == left
    # The cut retirement resumes next pass; the copies already read `unread`, so the
    # completed listing is still recorded.
    assert not result.removed and world.listings


async def test_empty_folder_query_needs_current_selected_folder_visibility(world: _World) -> None:
    await _register(world)
    assert world.source is not None
    world.source = dataclasses.replace(
        world.source, items=[{"type": "filter", "kinds": ["docs"], "in": "selected-folder"}]
    )
    await world.setup()  # Seal approval for the actual changed selection.
    original = world.handle
    checked: list[str] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com":
            if request.url.path == "/drive/v3/files":
                return httpx.Response(200, json={"files": []})
            if request.url.path == "/drive/v3/files/selected-folder":
                checked.append(request.url.path)
                return httpx.Response(404, json={"error": "notFound"})
        return await original(request)

    world.handle = provider
    result, _ = await _work(world)
    assert checked == ["/drive/v3/files/selected-folder"]
    assert not result.complete and not world.listings and not world.document_writes


async def test_consecutive_failed_exports_resume_the_mirror_wait_counter(world: _World) -> None:
    await _register(world)
    original = world.handle

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/drive/v3/files/file/export":
            return httpx.Response(500, json={"error": "temporary"})
        return await original(request)

    world.handle = provider
    first, _ = await _work(world)
    assert first.waits["file"][1] == 1 and not first.complete
    saved = await _persist(world, first)
    assert json.loads(saved["detail"])["file_waits"]["file"][1] == 1
    second, _ = await _work(world)
    assert second.waits["file"][1] == 2 and not second.complete
    assert not world.document_writes


@pytest.mark.parametrize("explicit_full", [False, True])
async def test_whole_enumeration_does_not_regrant_a_settled_revision_before_full_due(
    world: _World, explicit_full: bool
) -> None:
    await _register(world)
    assert world.source is not None
    now = datetime.now(UTC).replace(microsecond=0).isoformat()
    detail = {
        "full_listed_at": now,
        "file_waits": {"file": [_file()["modifiedTime"], 3, "too_large"]},
    }
    world.states.append(
        {
            "org": "team",
            "namespace": _MIRROR,
            "state_key": sync.store.state_key(world.source.source_id),
            "state_value": "",
            "detail": json.dumps(detail),
        }
    )
    original = world.handle
    exports: list[str] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/drive/v3/files/file/export":
            exports.append(request.url.path)
        return await original(request)

    world.handle = provider
    asked = (
        {"requested_at": "explicit-request", "full": True}
        if explicit_full
        else {"file_waits": {}, "full_listed_at": "forged-namespace-state"}
    )
    result, _ = await _work(world, asked=asked)
    assert result.documents_seen == 1  # Both paths still enumerate the whole union.
    assert result.full is explicit_full
    assert len(exports) == int(explicit_full)
    if explicit_full:
        assert result.waits_reset_for == "explicit-request" and result.changed == 1
    else:
        assert result.waits == detail["file_waits"] and result.changed == 0


async def _with_a_second_person(world: _World) -> None:
    assert world.source is not None
    world.source = dataclasses.replace(
        world.source,
        crawl_options={
            **world.source.crawl_options,
            "subjects": [
                {"type": "person", "email": "one@example.com"},
                {"type": "person", "email": "two@example.com"},
            ],
        },
    )
    await world.setup()


def _second_person(world: _World, request: httpx.Request) -> httpx.Response | None:
    """The Directory's and the token endpoint's answers for the second selected person,
    whose Drive requests carry `Bearer second-person-access`."""
    if request.url.host == "admin.googleapis.com" and request.url.path.rsplit("/", 1)[1] in {
        "two@example.com",
        "provider-two",
    }:
        return httpx.Response(
            200,
            json={
                "id": "provider-two",
                "primaryEmail": "two@example.com",
                "aliases": [],
                "customerId": "workspace",
                "suspended": False,
                "archived": False,
            },
        )
    if request.url.host == "oauth2.googleapis.com":
        form = parse_qs(request.content.decode())
        claims = jwt.decode(
            form["assertion"][0],
            world.account[1],
            algorithms=["RS256"],
            audience="https://oauth2.googleapis.com/token",
        )
        if claims["sub"] == "two@example.com":
            assert claims["scope"] == gdrive.ReadScope.DRIVE.value
            return httpx.Response(
                200,
                json={
                    "access_token": "second-person-access",
                    "token_type": "Bearer",
                    "expires_in": 60,
                },
            )
    return None


async def test_one_presenters_absence_cannot_retire_another_presenters_reached_file(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)
    await _with_a_second_person(world)
    checked = _copies(world, monkeypatch, 1)
    original = world.handle
    lookups: list[str] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        if (answer := _second_person(world, request)) is not None:
            return answer
        if request.url.host == "www.googleapis.com":
            if request.url.path == "/drive/v3/files":
                return httpx.Response(200, json={"files": []})
            if request.url.path == "/drive/v3/files/missing-0":
                bearer = request.headers["authorization"]
                lookups.append(bearer)
                if bearer == "Bearer private-person-access":
                    return httpx.Response(404, json={"error": "notFound"})
                assert bearer == "Bearer second-person-access"
                return httpx.Response(200, json=_file("missing-0"))
        return await original(request)

    world.handle = provider
    result, _ = await _work(world)
    assert lookups == ["Bearer private-person-access", "Bearer second-person-access"]
    assert result.complete and not result.removed and not checked


async def test_configured_file_bound_refuses_the_whole_native_turn_before_publication(
    world: _World,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await _register(world)
    monkeypatch.setattr(settings, "knowledge_crawl_max_files", 1)
    original = world.handle
    listed = []

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com" and request.url.path == "/drive/v3/files":
            listed.append(request)
            return httpx.Response(
                200,
                json={
                    "files": [_file("first"), _file("second")],
                    "incompleteSearch": False,
                },
            )
        return await original(request)

    world.handle = provider
    result, _ = await _work(world)
    assert listed and result.status != "ok" and not result.complete
    assert not world.document_writes and not world.chunk_writes and not world.listings
    assert not world.embedded


async def test_only_the_completed_listing_guard_re_reads_grants_in_a_turn(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)
    guards: list[bool] = []
    real = crawl_authority.Authority.publication_guard

    @asynccontextmanager
    async def recorded(self: crawl_authority.Authority, *, fresh: bool = False) -> Any:
        guards.append(fresh)
        async with real(self, fresh=fresh):
            yield

    monkeypatch.setattr(crawl_authority.Authority, "publication_guard", recorded)
    result, _ = await _work(world, asked={"requested_at": "explicit-request", "full": True})
    assert result.changed == 1
    # The document's write keeps the cached grants; the completed listing comes last.
    assert guards[-1] is True and guards.count(True) == 1 and len(guards) > 1


async def test_an_absence_check_stops_when_the_pass_runs_out_of_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    people = tuple(Person("workspace", f"id-{n}", f"p{n}@example.com", ()) for n in range(3))
    asked: list[str] = []
    now = time.monotonic()
    run = sync.Pass(sync.PassBudget(now, now + 20), 5)

    async def _done() -> None:
        return None

    class _Authority:
        async def drive(self, person: Person) -> Any:
            asked.append(person.id)
            if len(asked) == 2:
                run.budget = sync.PassBudget(now, now)  # the pass's time is up
            return SimpleNamespace(check=_done)

    async def gone(*_a: Any) -> bool:
        return True

    monkeypatch.setattr(sync, "file_gone", gone)
    result = sync.TurnResult()
    observations = {p.id: SimpleNamespace() for p in people}
    expansion = Expansion("workspace", people, ())
    got = await source_sync_crawl._gone(_Authority(), expansion, observations, "f", result, run)
    # The third presenter is never asked: the copy stays, and the budget is not charged.
    assert got is None and asked == ["id-0", "id-1"] and run.left == 5


async def test_only_a_changed_list_is_written_again() -> None:
    same = access_list.AccessList(emails=("a@example.com",))
    wider = access_list.AccessList(emails=("a@example.com", "b@example.com"))
    copies = [
        {"source_uri": "kept", "source_revision": "r1", "access_json": access_list.to_json(same)},
        {"source_uri": "gone", "source_revision": "r1", "access_json": access_list.to_json(same)},
        {
            "source_uri": "unread",
            "source_revision": "r1",
            "access_json": access_list.to_json(access_list.UNREAD),
        },
    ]

    def listed(access: access_list.AccessList) -> File:
        return SimpleNamespace(access=access, metadata={"modifiedTime": "r1"})  # type: ignore[return-value]

    held = {copy["source_uri"]: copy["access_json"] for copy in copies}
    lists = source_sync_crawl._changed_lists(
        copies, {"kept": listed(same), "new": listed(wider)}, held
    )
    # The unchanged copy and the copy already unread are not written again.
    assert lists == {"gone": access_list.UNREAD, "new": wider}


async def test_a_committed_head_the_store_has_not_published_is_compared() -> None:
    narrow = access_list.AccessList(emails=("a@example.com",))
    wide = access_list.AccessList(emails=("a@example.com", "b@example.com"))
    copies = [
        {"source_uri": "c", "source_revision": "r1", "access_json": access_list.to_json(narrow)}
    ]
    # The authority's head widened it; the published row still reads narrow.
    held = {"c": access_list.to_json(wide)}
    listed = {"c": SimpleNamespace(access=narrow, metadata={"modifiedTime": "r1"})}
    lists = source_sync_crawl._changed_lists(copies, listed, held)  # type: ignore[arg-type]
    assert lists == {"c": narrow}


async def test_the_authority_outlasts_the_pass_budget_for_its_closing_checks(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)
    deadlines: list[float] = []
    real = crawl_authority.resolve

    async def recorded(source: Any, *, deadline: float, **kwargs: Any) -> Any:
        deadlines.append(deadline)
        return await real(source, deadline=deadline, **kwargs)

    monkeypatch.setattr(crawl_authority, "resolve", recorded)
    _result, run = await _work(world)
    # The pass stops new work at its budget; the guards that close a cut turn still run.
    assert deadlines == [run.budget.stop_after + source_sync_crawl._CLOSE_S]


async def test_a_turn_cut_by_time_in_retirement_still_records_its_listing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)
    assert world.source is not None
    _copies(world, monkeypatch, 1)
    now = time.monotonic()
    run = sync.Pass(sync.PassBudget(now, now + 20), 10)

    stopped = run.budget.stop_after

    async def out_of_time(
        authority: Any,
        expansion: Any,
        observations: Any,
        file_id: str,
        result: sync.TurnResult,
        run_: sync.Pass,
    ) -> None:
        # The pass's budget runs out while an absence is asked, as `_gone` reports it, and
        # the authority's clock is past the budget's stop but inside its margin.
        run_.budget = sync.PassBudget(now, time.monotonic())
        monkeypatch.setattr(crawl_authority, "_now", lambda: stopped + 1)
        result.mark(sync.TurnMark.PASS_BOUND, bound=CUT_TIME)
        return None

    monkeypatch.setattr(source_sync_crawl, "_gone", out_of_time)
    with acting_as(None), pipeline_actor(SYNC_WORKER_ACTOR), private_sync.scope():
        result = await source_sync_crawl.turn(world.source, {"detail": "{}"}, run)
    # The authority's deadline came from the budget plus its margin, so the cut turn's
    # closing checks still run and it records its listing.
    assert result.status == "ok" and sync.TurnMark.PASS_BOUND in result.marks
    assert world.listings


async def test_lookups_that_spend_the_pass_still_retire_the_copies_they_confirmed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a turn whose absence lookups ran out the pass's time drops the copies they
    confirmed gone: the next turn asks about the same copies first and can run out again,
    so they would never be retired."""
    await _register(world)
    assert world.source is not None
    _copies(world, monkeypatch, 2)
    now = time.monotonic()
    run = sync.Pass(sync.PassBudget(now, now + 20), 10)
    stopped = run.budget.stop_after
    asked: list[str] = []

    async def gone_then_out_of_time(
        authority: Any,
        expansion: Any,
        observations: Any,
        file_id: str,
        result: sync.TurnResult,
        run_: sync.Pass,
    ) -> bool:
        asked.append(file_id)
        run_.budget = sync.PassBudget(now, time.monotonic())  # spent while it asked
        monkeypatch.setattr(crawl_authority, "_now", lambda: stopped + 1)
        return True

    pages: list[list[str]] = []

    async def retire_page(src: Any, uris: Any, **_: Any) -> set[str]:
        pages.append(list(uris))
        return set(uris)

    monkeypatch.setattr(source_sync_crawl, "_gone", gone_then_out_of_time)
    monkeypatch.setattr(sync, "retire_page", retire_page)
    with acting_as(None), pipeline_actor(SYNC_WORKER_ACTOR), private_sync.scope():
        result = await source_sync_crawl.turn(world.source, {"detail": "{}"}, run)
    # The copy asked about is retired; the one after it waits for a later turn.
    assert asked == ["missing-0"] and result.removed == 1
    assert pages == [
        [mirror_uri("https://docs.google.com/document/d/missing-0", world.source.source_id)]
    ]
    assert result.pass_bound == CUT_TIME and world.listings


@pytest.mark.retirement_records
async def test_retirements_past_the_budget_leave_the_listing_guard_its_margin(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the retirements a complete listing confirmed run on into the time the
    listing guard and the closing checks keep before the authority's deadline: a guard
    past the deadline refuses, and the turn fails with its listing unrecorded. Here the
    lookups end at the pass's budget and each retirement takes 7 s of the 30 s margin."""
    await _register(world)
    assert world.source is not None
    _copies(world, monkeypatch, 5)
    now = time.monotonic()
    run = sync.Pass(sync.PassBudget(now, now + 20), 10)
    clock = [run.budget.stop_after]  # the authority's, from the end of the lookups

    async def gone(
        authority: Any,
        expansion: Any,
        observations: Any,
        file_id: str,
        result: sync.TurnResult,
        run_: sync.Pass,
    ) -> bool:
        monkeypatch.setattr(crawl_authority, "_now", lambda: clock[0])
        return True

    async def slow_retire(src: Any, uri: str, *, decided: Decided) -> bool:
        clock[0] += 7
        return True

    async def no_heads(org: str, ns: str, uris: Any) -> dict[str, Any]:
        return {}

    inserts: list[dict[str, str]] = []

    async def insert(rows: Any, **_: Any) -> None:
        inserts.append({r["source_uri"]: r["state"] for r in rows})

    monkeypatch.setattr(source_sync_crawl, "_gone", gone)
    monkeypatch.setattr(sync, "retire", slow_retire)
    monkeypatch.setattr(document_removals.document_state, "head_facts", no_heads)
    monkeypatch.setattr(removals_store, "insert", insert)
    with acting_as(None), pipeline_actor(SYNC_WORKER_ACTOR), private_sync.scope():
        result = await source_sync_crawl.turn(world.source, {"detail": "{}"}, run)
    # Two retirements end 14 s past the budget; a third would start inside the last 20 s.
    assert result.status == "ok" and result.pass_bound == CUT_TIME and world.listings
    assert result.removed == 2
    uris = [
        mirror_uri(f"https://docs.google.com/document/d/missing-{i}", world.source.source_id)
        for i in range(5)
    ]
    assert inserts == [
        dict.fromkeys(uris, "candidate"),
        {u: "removed" if u in uris[:2] else "cancelled" for u in uris},
    ]


async def test_a_publication_owed_when_the_copies_are_read_holds_the_listing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)
    world.owed_answers = ["owed", ""]
    order: list[str] = []
    owed, copies = documents.publications_owed, source_sync_crawl.store.every_copy

    async def owed_read(*args: Any) -> str:
        order.append("owed")
        return await owed(*args)

    async def copies_read(*args: Any, **kwargs: Any) -> Any:
        order.append("copies")
        return await copies(*args, **kwargs)

    monkeypatch.setattr(documents, "publications_owed", owed_read)
    monkeypatch.setattr(source_sync_crawl.store, "every_copy", copies_read)
    result, _ = await _work(world, asked={"requested_at": "explicit-request", "full": True})
    assert not world.listings
    assert "publication: a write is not in ClickHouse yet" in result.note
    # A head ClickHouse lacks is not among the copies, so owed is read before them.
    assert order[:2] == ["owed", "copies"]


async def test_a_parked_publication_names_the_backlog(world: _World) -> None:
    await _register(world)
    world.owed_answers = ["", "parked"]
    result, _ = await _work(world, asked={"requested_at": "explicit-request", "full": True})
    assert not world.listings
    assert "see the knowledge delivery backlog" in result.note


async def test_a_permission_read_serves_its_revision_and_a_failed_one_is_tried_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []
    answers = {"a": [{"emailAddress": "x@example.com"}], "b": [{"emailAddress": "y@example.com"}]}

    async def file_permissions(_token: Any, file_id: str) -> Any:
        reads.append(file_id)
        if file_id == "b" and reads.count("b") == 1:
            raise gdrive.VendorError("permissions unavailable")
        return answers[file_id]

    async def no_pause(_s: float) -> None:
        return None

    async def checked() -> None:
        return None

    monkeypatch.setattr(gdrive, "file_permissions", file_permissions)
    monkeypatch.setattr(source_sync_crawl.asyncio, "sleep", no_pause)
    token = SimpleNamespace(check=checked)
    now = time.monotonic()
    run = sync.Pass(sync.PassBudget(now, now + 20), 5)
    cache: dict[tuple[str, str], Any] = {}
    result = sync.TurnResult()

    def listing() -> list[dict[str, Any]]:
        return [{"id": "a", "modifiedTime": "r1"}, {"id": "b", "modifiedTime": "r1"}]

    first = listing()
    await source_sync_crawl._read_permissions(token, first, cache, run, result)  # type: ignore[arg-type]
    second = listing() + [{"id": "a", "modifiedTime": "r2"}]
    await source_sync_crawl._read_permissions(token, second, cache, run, result)  # type: ignore[arg-type]
    # "a" r1 is read once for both people, "b" again after its failed read, "a" r2 anew.
    assert reads == ["a", "b", "b", "a"]
    assert first[1]["permissions"] is None and "could not be read" in result.note
    assert second[0]["permissions"] == answers["a"] and second[1]["permissions"] == answers["b"]
    assert second[2]["permissions"] == answers["a"]


async def test_a_listing_s_own_permission_list_serves_later_readers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[str] = []

    async def file_permissions(_token: Any, file_id: str) -> Any:
        reads.append(file_id)
        return None

    async def checked() -> None:
        return None

    monkeypatch.setattr(gdrive, "file_permissions", file_permissions)
    now = time.monotonic()
    run = sync.Pass(sync.PassBudget(now, now + 20), 5)
    cache: dict[tuple[str, str], Any] = {}
    shared = [{"emailAddress": "x@example.com"}]
    token = SimpleNamespace(check=checked)
    failed = [{"id": "a", "modifiedTime": "r1"}]
    sharer = [{"id": "a", "modifiedTime": "r1", "permissions": shared}]
    viewer = [{"id": "a", "modifiedTime": "r1"}]
    for listed in (failed, sharer, viewer):
        await source_sync_crawl._read_permissions(token, listed, cache, run, None)  # type: ignore[arg-type]
    # The first reader's read gave nothing; the sharer's listing carried the list, so the
    # viewer after it needs no read.
    assert reads == ["a"] and viewer[0]["permissions"] == shared


async def test_a_pass_that_runs_out_while_listing_is_bounded_not_failed(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)
    real = source_sync_crawl.items.list_items

    async def ran_out(*args: Any, **kwargs: Any) -> Any:
        listing = await real(*args, **kwargs)
        listing.ran_out = True
        return listing

    monkeypatch.setattr(source_sync_crawl.items, "list_items", ran_out)
    result, _ = await _work(world)
    assert result.status == "ok" and sync.TurnMark.PASS_BOUND in result.marks
    assert not world.listings and not world.document_writes


async def test_a_drive_rate_limit_while_listing_reads_as_rate_limited(world: _World) -> None:
    await _register(world)
    original = world.handle

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com" and request.url.path == "/drive/v3/files":
            return httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}})
        return await original(request)

    world.handle = provider
    result, _ = await _work(world)
    assert result.status == "rate_limited" and not world.listings


async def test_a_refused_drive_credential_while_listing_reads_as_invalid(world: _World) -> None:
    await _register(world)
    original = world.handle

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com" and request.url.path == "/drive/v3/files":
            return httpx.Response(401, json={"error": {"status": "UNAUTHENTICATED"}})
        return await original(request)

    world.handle = provider
    result, _ = await _work(world)
    assert result.status == "credential_invalid" and not world.listings


@pytest.mark.parametrize("cut", ["search", "lost-item", "walk"])
async def test_an_incomplete_listing_fails_the_turn_as_incomplete(
    world: _World, monkeypatch: pytest.MonkeyPatch, cut: str
) -> None:
    await _register(world)
    original = world.handle
    listed = source_sync_crawl.items.list_items

    async def provider(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.googleapis.com" and request.url.path == "/drive/v3/files":
            return httpx.Response(200, json={"files": [], "incompleteSearch": True})
        return await original(request)

    async def cut_listing(*args: Any, **kwargs: Any) -> Any:
        listing = await listed(*args, **kwargs)
        if cut == "lost-item":
            return dataclasses.replace(listing, lost_item=True)
        return dataclasses.replace(listing, walk_cut="more subfolders than a walk reads")

    if cut == "search":
        world.handle = provider
    else:
        monkeypatch.setattr(source_sync_crawl.items, "list_items", cut_listing)
    result, _ = await _work(world)
    assert (result.status, result.error) == ("failed", "crawl observation incomplete")
    assert not world.listings and not world.document_writes


async def test_a_union_over_its_file_bound_says_so_before_reading_permissions(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)
    await _with_a_second_person(world)
    monkeypatch.setattr(settings, "knowledge_crawl_max_files", 1)
    original = world.handle
    permission_reads: list[str] = []

    async def provider(request: httpx.Request) -> httpx.Response:
        if (answer := _second_person(world, request)) is not None:
            return answer
        if request.url.host == "www.googleapis.com" and request.url.path == "/drive/v3/files":
            second = request.headers["authorization"] == "Bearer second-person-access"
            listed = _file("second" if second else "first")
            if second:
                del listed["permissions"]  # a viewer's file, which needs its own read
            return httpx.Response(200, json={"files": [listed]})
        if request.url.path.endswith("/permissions"):
            permission_reads.append(request.url.path)
        return await original(request)

    world.handle = provider
    result, _ = await _work(world)
    assert (result.status, result.error) == ("failed", "crawl union exceeds its file bound")
    assert not permission_reads
    assert not world.listings and not world.document_writes


async def test_stale_groups_left_record_no_listing(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _register(world)

    bounds: list[int] = []

    async def stale_left(*_a: Any, maximum: int, **_k: Any) -> None:
        bounds.append(maximum)
        raise ValueError("crawl membership has stale groups left")

    monkeypatch.setattr(source_sync_crawl.crawl_publication, "groups", stale_left)
    with pytest.raises(ValueError, match="stale groups left"):
        await _work(world)
    assert not world.listings
    # The turn bounds its group write by the configured group bound.
    assert bounds == [settings.knowledge_crawl_max_groups]
