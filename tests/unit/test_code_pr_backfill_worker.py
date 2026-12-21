"""code_pr_history: after the syncs, each pass walks a GitHub entry's history window back
from where the last walk stopped, up to `code_pr_backfill_prs_per_hour`, so its
merged-PR ledger reaches `code_pr_backfill_months` without `loom code backfill-prs`;
the command runs the same walk to its end."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Iterator
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.clients.github import GitHubError, MergedPR, RateLimited
from server.code.workers import pr_history as w
from server.core import ttl_cache
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.clock_fake import ManualClock
from tests.unit.code_fixtures import repo_config

NOW = datetime(2026, 12, 2, 12, 0, 0)
LAST = date.fromordinal(NOW.date().toordinal() - 360).isoformat()  # the window's oldest day


@pytest.fixture(autouse=True)
def clock() -> Iterator[ManualClock]:
    """The walk's hour, back-off and search pacing, on a manual clock and fresh per test."""
    clock = ManualClock(t=10_000.0)
    with (
        patch.object(w, "time", SimpleNamespace(monotonic=clock.monotonic)),
        patch.object(ttl_cache, "time", SimpleNamespace(monotonic=clock.monotonic)),
        patch.object(w, "asyncio", SimpleNamespace(sleep=clock.async_sleep)),
        patch.object(w, "_walked", []),
        patch.object(w, "_searched", {}),
    ):
        yield clock


class _Open:
    seconds = 675.0

    def exhausted(self) -> bool:
        return False


def _entry(ns: str, **kw: Any) -> Any:
    fields = {"org": "o", "namespace": ns, "repo": f"Org/{ns}", "github_token": "tok", **kw}
    return repo_config(**fields)


def _repo(state: dict[tuple[str, str], str]) -> tuple[AsyncMock, list[int]]:
    written: list[int] = []
    held: dict[tuple[str, date], set[int]] = {}

    def insert(_table: str, rows: list[dict[str, Any]]) -> None:
        for r in rows:
            written.append(r["pr_number"])
            held.setdefault((r["namespace"], r["merged_at"].date()), set()).add(r["pr_number"])

    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get((ns, key), "")
    repo.set_state.side_effect = lambda org, ns, key, value: state.__setitem__((ns, key), value)
    repo.insert_rows.side_effect = insert
    repo.pr_numbers_merged_on.side_effect = lambda org, ns, day: set(held.get((ns, day), ()))
    repo.gh_item_titles.return_value = {}
    return repo, written


def _indexed(*namespaces: str) -> dict[tuple[str, str], str]:
    return {(ns, "git_head"): "a" * 40 for ns in namespaces}


def _merged(day: str, n: int) -> MergedPR:
    at = datetime.fromisoformat(f"{day}T10:00:00")
    return MergedPR(
        number=n, title=f"PR {n}", author="a", labels=[],
        merge_commit_sha="f" * 40, merged_at=at, updated_at=at, files=["a.py"],
    )  # fmt: skip


def _two_a_day(asked: list[tuple[str, str]]) -> Any:
    """A day window of two PRs per (repository, day), numbered on first sight, that
    skips the numbers it is told to and paces as the walk asks."""
    numbers: dict[tuple[str, str], tuple[int, int]] = {}

    async def window(
        name: str, _token: str, day: str, *, skip: Any = (), pace: Any = None, **_: Any
    ) -> AsyncIterator[MergedPR]:
        if pace is not None:
            await pace()
        asked.append((name, day))
        first = 1000 + 2 * len(numbers)
        for n in numbers.setdefault((name, day), (first, first + 1)):
            if n not in skip:
                yield _merged(day, n)

    return window


def _raising(exc: Exception) -> Any:
    async def window(*_: Any, **__: Any) -> AsyncIterator[MergedPR]:
        for pr in ():
            yield pr
        raise exc

    return window


async def _pass(
    repos: list[Any],
    repo: Any,
    window: Any,
    *,
    down: str = "",
    erased: str = "",
    budget: Any = None,
    per_hour: int = 5,
    synced: list[str] | None = None,
) -> Any:
    async def _sync(cfg: Any, *_: Any) -> bool:
        if synced is not None:
            synced.append(cfg.namespace)
        return cfg.namespace != down  # False: the forge did not answer this pass's sync

    async def _erasing(_org: str, ns: str) -> bool:
        return ns == erased

    async def _noop(*_: Any) -> None:
        return None

    with (
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.code.domain.index.repos.configured_repos", return_value=repos),
        patch("server.clients.github.merged_prs_window", window),
        patch.object(w, "naive_utc_now", return_value=NOW),
        patch("server.code.app.index.erasing.being_erased", _erasing),
        patch.object(w, "_pass_budget", return_value=budget or _Open()),
        patch.object(w, "_sync_repo", _sync),
        patch.object(w, "_sync_items", _noop),
        patch.object(w, "_fill_pr_heads", _noop),
        patch.object(w.run_links, "resolve_pending", _noop),
        patch.object(settings, "code_pr_backfill_prs_per_hour", per_hour),
    ):
        return await w.run_pass()


@pytest.mark.asyncio
async def test_the_walk_reads_its_hourly_share_and_the_next_hour_resumes(
    clock: ManualClock,
) -> None:
    state = _indexed("code-a", "code-b")
    repo, written = _repo(state)
    asked: list[tuple[str, str]] = []
    window = _two_a_day(asked)
    entries = [_entry("code-a"), _entry("code-b")]

    first = await _pass(entries, repo, window)
    # The hour's 5 are spent on the third day's first PR, and the next entry waits.
    assert asked == [("Org/code-a", d) for d in ("2026-12-02", "2026-12-01", "2026-11-30")]
    assert first.prs_backfilled == len(written) == 5
    assert state[("code-a", "pr_backfill_date")] == "2026-11-30"

    # A pass in the same hour reads nothing, whatever the interval.
    assert (await _pass(entries, repo, window)).prs_backfilled == 0
    assert len(asked) == 3

    # An hour on, the walk reads the rest of the cut day first, and nothing twice.
    clock.advance(3600)
    assert (await _pass(entries, repo, window)).prs_backfilled == 5
    assert [d for _, d in asked[3:]] == ["2026-11-30", "2026-11-29", "2026-11-28"]
    assert len(set(written)) == len(written) == 10


@pytest.mark.asyncio
async def test_each_walk_steps_trailer_counts_reach_the_pass() -> None:
    """The markers each day's trailers wrote, and the run ids they named that several
    namespaces hold, are the pass's `trailer_markers` and `trailers_ambiguous`."""
    repo, _ = _repo(_indexed("code-a"))
    read: list[int] = []

    async def trailers(cfg: Any, prs: list[Any]) -> Any:
        read.append(len(prs))
        return w.run_links.TrailerMarks(written=len(prs), ambiguous=1)

    with patch.object(w.run_links, "record_trailers", trailers):
        result = await _pass([_entry("code-a")], repo, _two_a_day([]))
    assert read == [2, 2, 1]
    assert (result.trailer_markers, result.trailers_ambiguous) == (5, 3)


@pytest.mark.asyncio
async def test_each_walk_steps_queue_counts_reach_the_pass() -> None:
    """The descriptions each day queued for read-back, and those it held already, are the
    pass's `pr_reads_queued` and `prs_unchanged`; the queue sees the day's PRs."""
    repo, _ = _repo(_indexed("code-a"))
    read: list[list[int]] = []

    async def queue(cfg: Any, prs: list[Any]) -> Any:
        read.append([pr.number for pr in prs])
        return w.pr_decision_queue.Queued(queued=1, unchanged=len(prs) - 1)

    with patch.object(w.pr_decision_queue, "enqueue_reads", queue):
        result = await _pass([_entry("code-a")], repo, _two_a_day([]))
    assert read == [[1000, 1001], [1002, 1003], [1004]]
    assert (result.pr_reads_queued, result.prs_unchanged) == (3, 2)


@pytest.mark.asyncio
async def test_a_rate_limit_stops_the_walk_on_that_token_only() -> None:
    state = _indexed("code-a", "code-b", "code-c")
    repo, written = _repo(state)
    asked: list[str] = []

    async def window(name: str, _token: str, day: str, **_: Any) -> AsyncIterator[MergedPR]:
        asked.append(name)
        if name == "Org/code-a":
            raise RateLimited("rate limited until 1796210000")
        yield _merged(day, 7)

    entries = [_entry("code-a"), _entry("code-b"), _entry("code-c", github_token="other")]
    result = await _pass(entries, repo, window)
    # code-b shares code-a's token; code-c has its own.
    assert asked[0] == "Org/code-a" and "Org/code-b" not in asked and "Org/code-c" in asked
    assert ("code-a", "pr_backfill_date") not in state
    assert result.note == "o/code-a backfill: rate limited until 1796210000"
    assert result.errors == []
    assert set(written) == {7}


@pytest.mark.asyncio
async def test_a_failed_walk_is_recorded_and_waits_an_hour_while_the_next_is_walked(
    clock: ManualClock,
) -> None:
    # code-c's walk has two days left to read, the 359th and 360th back.
    near_end = date.fromordinal(NOW.date().toordinal() - 359).isoformat()
    state = {**_indexed("code-a", "code-b", "code-c"), ("code-c", "pr_backfill_date"): near_end}
    repo, written = _repo(state)
    asked: list[str] = []

    async def window(name: str, _token: str, day: str, **_: Any) -> AsyncIterator[MergedPR]:
        asked.append(name)
        if name == "Org/code-a":
            raise GitHubError("GET /search/issues -> 502")
        yield _merged(day, 8 if name == "Org/code-b" else 9)

    def insert(table: str, rows: list[dict[str, Any]]) -> None:
        if rows[0]["namespace"] == "code-b":
            raise RuntimeError("insert refused")
        written.extend(r["pr_number"] for r in rows)

    repo.insert_rows.side_effect = insert
    entries = [_entry("code-a"), _entry("code-b"), _entry("code-c")]
    result = await _pass(entries, repo, window)
    assert result.errors == [
        "o/code-a backfill: GET /search/issues -> 502",
        "o/code-b backfill: RuntimeError",
    ]
    assert ("code-a", "pr_backfill_date") not in state
    assert ("code-b", "pr_backfill_date") not in state
    assert written == [9, 9]

    # With 2 of the hour's 5 left (code-b's read is charged though its write failed),
    # code-a waits the hour out after GitHub's error, the failed insert is tried again
    # at the next pass, and code-c is done.
    asked.clear()
    await _pass(entries, repo, window)
    assert asked == ["Org/code-b"]
    clock.advance(3600)
    asked.clear()
    await _pass(entries, repo, window)
    assert {"Org/code-a", "Org/code-b"} <= set(asked)


@pytest.mark.asyncio
async def test_a_walk_whose_write_fails_is_charged_for_what_it_read() -> None:
    state = _indexed("code-a", "code-b")
    repo, written = _repo(state)
    asked: list[tuple[str, str]] = []
    store = repo.insert_rows.side_effect

    def insert(table: str, rows: list[dict[str, Any]]) -> None:
        if len(written) == 4:
            raise RuntimeError("insert refused")
        store(table, rows)

    repo.insert_rows.side_effect = insert
    result = await _pass([_entry("code-a"), _entry("code-b")], repo, _two_a_day(asked))
    # code-a read the hour's fifth PR on its third day before that write failed: the read
    # is charged, so code-b waits.
    assert [n for n, _ in asked] == ["Org/code-a"] * 3
    assert result.prs_backfilled == len(written) == 4
    assert result.errors == ["o/code-a backfill: RuntimeError"]


@pytest.mark.asyncio
async def test_every_entry_syncs_before_any_is_walked() -> None:
    state = {
        **_indexed("code-a", "code-b"),
        **{(ns, "pr_backfill_date"): LAST for ns in ("code-a", "code-b")},
    }
    repo, _ = _repo(state)
    events: list[str] = []

    async def window(name: str, *_: Any, **__: Any) -> AsyncIterator[MergedPR]:
        events.append(name)
        for pr in ():
            yield pr

    await _pass([_entry("code-a"), _entry("code-b")], repo, window, synced=events)
    assert events == ["code-a", "code-b", "Org/code-a", "Org/code-b"]


@pytest.mark.asyncio
async def test_a_github_error_inside_a_day_keeps_the_prs_read_before_it(
    clock: ManualClock,
) -> None:
    near_end = date.fromordinal(NOW.date().toordinal() - 359).isoformat()  # two days left
    state = {**_indexed("code-a"), ("code-a", "pr_backfill_date"): near_end}
    repo, written = _repo(state)
    failed: list[int] = []

    async def window(_name: str, _token: str, day: str, *, skip: Any, **_: Any) -> Any:
        for n in (11, 12) if day == near_end else (21,):
            if n in skip:
                continue
            if n == 12 and not failed:
                failed.append(n)
                raise GitHubError("GET /repos/Org/code-a/pulls/12 -> 502")
            yield _merged(day, n)

    result = await _pass([_entry("code-a")], repo, window, per_hour=10)
    assert written == [11] and result.prs_backfilled == 1
    assert result.errors == ["o/code-a backfill: GET /repos/Org/code-a/pulls/12 -> 502"]
    assert state[("code-a", "pr_backfill_date")] == near_end

    await _pass([_entry("code-a")], repo, window, per_hour=10)
    assert written == [11]  # within the hour the entry waits
    clock.advance(3600)
    await _pass([_entry("code-a")], repo, window, per_hour=10)
    assert written == [11, 12, 21]  # 11 is not read again


@pytest.mark.asyncio
async def test_a_finished_tokenless_forgejo_unanswered_or_erased_entry_reads_nothing() -> None:
    # The window's oldest day is 360 days back; the finished walk's cursor is past it.
    done = date.fromordinal(NOW.date().toordinal() - 361).isoformat()
    state = {
        **_indexed("done", "anon", "forge", "down", "erased"),
        ("done", "pr_backfill_date"): done,
    }
    repo, written = _repo(state)
    window = AsyncMock(return_value=[])
    forgejo = _entry(
        "forge",
        repo="forgejo.example.org/acme/widgets",
        git_remote="https://forgejo.example.org/acme/widgets.git",
        forge="forgejo",
    )
    entries = [
        _entry("done"), _entry("anon", github_token=""), forgejo, _entry("down"), _entry("erased")
    ]  # fmt: skip

    result = await _pass(entries, repo, window, down="down", erased="erased")
    window.assert_not_called()
    assert written == [] and result.prs_backfilled == 0 and result.errors == []


class _Cut:
    """A pass budget that runs out when the test says so."""

    seconds = 675.0
    over = False

    def exhausted(self) -> bool:
        return self.over


@pytest.mark.asyncio
async def test_a_day_the_budget_cuts_is_finished_by_the_next_passes_then_the_next_entry_walks() -> (
    None
):
    # Each entry has one day left, the window's oldest; code-a's has three PRs, and the
    # budget runs out while each of them is read.
    state = {
        **_indexed("code-a", "code-b"),
        **{(ns, "pr_backfill_date"): LAST for ns in ("code-a", "code-b")},
    }
    repo, written = _repo(state)
    budget = _Cut()
    reads: list[tuple[str, list[int]]] = []

    async def window(name: str, _token: str, day: str, *, skip: Any, **_: Any) -> Any:
        reads.append((name, []))
        for n in (1, 2, 3) if name == "Org/code-a" else ():
            if n not in skip:
                budget.over = True
                reads[-1][1].append(n)
                yield _merged(day, n)

    charged = []
    for _ in range(4):
        budget.over = False
        result = await _pass([_entry("code-a"), _entry("code-b")], repo, window, budget=budget)
        charged.append(result.prs_backfilled)
    # Each cut pass reads and writes the next of code-a's PRs; code-b waits until the
    # fourth pass finds the day done.
    assert reads == [
        ("Org/code-a", [1]), ("Org/code-a", [2]), ("Org/code-a", [3]), ("Org/code-a", []),
        ("Org/code-b", []),
    ]  # fmt: skip
    assert charged == [1, 1, 1, 0] and written == [1, 2, 3]
    assert state[("code-a", "pr_backfill_date")] < LAST


@pytest.mark.asyncio
async def test_a_zero_hourly_share_leaves_the_window_to_the_command() -> None:
    repo, written = _repo(_indexed("code-a"))
    window = AsyncMock(return_value=[])
    result = await _pass([_entry("code-a")], repo, window, per_hour=0)
    window.assert_not_called()
    assert written == [] and result.prs_backfilled == 0


@pytest.mark.asyncio
async def test_a_lost_lease_stops_the_walk_before_it_writes() -> None:
    state: dict[tuple[str, str], str] = {}
    repo, written = _repo(state)

    def lost() -> None:
        raise w.pass_context.PassStopped

    with (
        patch("server.clients.github.merged_prs_window", _two_a_day([])),
        patch.object(w, "naive_utc_now", return_value=NOW),
        patch.object(w.pass_context, "check_stop", lost),
        pytest.raises(w.pass_context.PassStopped),
    ):
        await w.walk_window(_entry("code-a"), repo, months=12, max_prs=100)
    assert written == [] and state == {}


def _github(monkeypatch: pytest.MonkeyPatch, search: Callable[[int], dict[str, Any]]) -> list[int]:
    from server.clients import github

    pulled: list[int] = []

    async def get_object(url: str, _token: str, params: Any = None) -> dict[str, Any]:
        if url.endswith("/search/issues"):
            return search(params["page"])
        pulled.append(int(url.rsplit("/", 1)[1]))
        at = "2026-12-01T10:00:00Z"
        return {"number": pulled[-1], "merged_at": at, "updated_at": at}

    async def files(*_: Any, **__: Any) -> list[str]:
        return ["a.py"]

    monkeypatch.setattr(github, "_get_object", get_object)
    monkeypatch.setattr(github, "pr_files", files)
    return pulled


@pytest.mark.asyncio
async def test_a_day_window_read_skips_held_prs_and_paces_each_search_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.clients import github

    pages = {1: [{"number": n} for n in range(1, 101)], 2: [{"number": 101}]}
    pulled = _github(monkeypatch, lambda page: {"items": pages.get(page, [])})
    paced: list[int] = []

    async def pace() -> None:
        paced.append(len(pulled))

    window = github.merged_prs_window(
        "o/r", "tok", "2026-12-01", skip=set(range(1, 100)), pace=pace
    )
    assert [pr.number async for pr in window] == pulled == [100, 101]
    assert paced == [0, 1]  # before each of the two search pages


@pytest.mark.asyncio
async def test_a_search_github_did_not_finish_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.clients import github

    pulled = _github(
        monkeypatch, lambda _page: {"incomplete_results": True, "items": [{"number": 1}]}
    )
    with pytest.raises(GitHubError, match="timed out"):
        [pr async for pr in github.merged_prs_window("o/r", "tok", "2026-12-01")]
    assert pulled == []


@pytest.mark.asyncio
async def test_the_sync_answers_false_when_github_does_not_answer() -> None:
    repo, _ = _repo({})
    for exc in (RateLimited("rate limited until 1796210000"), GitHubError("GET /pulls -> 502")):
        with patch.object(w, "_merged_prs", AsyncMock(side_effect=exc)):
            cfg = _entry("code-a")
            result = w.CodePrHistoryResult()
            assert await w._sync_repo(cfg, repo, result, w.KeepOut(cfg, w.WORKER_ACTOR)) is False


@pytest.mark.asyncio
async def test_one_tokens_searches_are_paced_across_walks_and_a_walk_stops_when_asked(
    clock: ManualClock,
) -> None:
    state: dict[tuple[str, str], str] = {}
    repo, written = _repo(state)
    asked: list[tuple[str, str]] = []
    with (
        patch("server.clients.github.merged_prs_window", _two_a_day(asked)),
        patch.object(w, "naive_utc_now", return_value=NOW),
    ):
        step = await w.walk_window(
            _entry("code-a"),
            repo,
            months=12,
            max_prs=100,
            stop=lambda: state.get(("code-a", "pr_backfill_date")) == "2026-11-30",
        )
        await w.walk_window(_entry("code-b"), repo, months=12, max_prs=1)
        await w.walk_window(_entry("code-c", github_token="other"), repo, months=12, max_prs=1)
    assert [n for n, _ in asked] == ["Org/code-a", "Org/code-a", "Org/code-b", "Org/code-c"]
    assert step.resume_day == state[("code-a", "pr_backfill_date")] == "2026-11-30"
    assert len(written) == 6  # code-b's step stops at its one PR
    # The token's second and third searches wait; the other token's first does not.
    assert clock.sleeps == [w._SEARCH_GAP_S, w._SEARCH_GAP_S]


async def _backfill_prs(args: Any, repo: Any, window: Any) -> int:
    from server.cli import code_prs

    with (
        patch.object(code_prs, "connect_code_plane", AsyncMock()),
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch("server.clients.github.merged_prs_window", window),
        patch.object(w, "naive_utc_now", return_value=NOW),
    ):
        return await code_prs._backfill_prs(args)


@pytest.mark.asyncio
async def test_backfill_prs_runs_the_walk_to_its_end_or_to_a_rate_limit(
    capsys: pytest.CaptureFixture[str],
) -> None:
    from server.cli import code_prs

    state: dict[tuple[str, str], str] = {("code-a", "pr_backfill_date"): "2026-11-04"}
    repo, written = _repo(state)
    asked: list[tuple[str, str]] = []
    args = SimpleNamespace(months=1, max_prs=100_000)

    limited = _raising(RateLimited("rate limited until 1796210000"))
    with patch.object(code_prs, "_repo_cfg", return_value=_entry("code-a")):
        assert await _backfill_prs(args, repo, limited) == 1
        assert "cursor kept at 2026-11-04" in capsys.readouterr().err
        # One month back is 30 days: the walk resumes at its cursor, ends past 2026-11-02.
        assert await _backfill_prs(args, repo, _two_a_day(asked)) == 0
    assert [d for _, d in asked] == ["2026-11-04", "2026-11-03", "2026-11-02"]
    assert len(written) == 6 and state[("code-a", "pr_backfill_date")] == "2026-11-01"
    assert "backfill-prs: 6 PRs; next resume day 2026-11-01" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_backfill_prs_without_a_namespace_writes_under_the_entry_it_reads() -> None:
    """With no --namespace and a scalar namespace no entry names, the command reads the
    first configured entry: its PRs and cursor go under that entry's namespace."""
    from server.code.domain.index import repos as r

    state: dict[tuple[str, str], str] = {}
    repo, _ = _repo(state)
    namespaces: list[str] = []
    repo.insert_rows.side_effect = lambda table, rows: namespaces.extend(
        x["namespace"] for x in rows
    )
    args = SimpleNamespace(org="o", namespace=None, months=1, max_prs=3)  # a day and one PR
    with (
        patch.object(r, "default_code_namespace", return_value="code-scalar"),
        patch.object(r, "repo_for_namespace", return_value=None),
        patch.object(r, "page_namespaces", return_value=set()),
        patch.object(r, "configured_repos", return_value=[_entry("code-a")]),
    ):
        assert await _backfill_prs(args, repo, _two_a_day([])) == 0
    assert set(namespaces) == {"code-a"}
    assert {ns for ns, _key in state} == {"code-a"}


def _ledger_row(number: int, ns: str, merged_utc: str, tombstoned: bool = False) -> str:
    gone = "toDateTime('2026-12-02 00:00:00', 'UTC')" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.code_pr_history (org, namespace, pr_number, merged_at, tombstoned_at) "
        f"VALUES ('o', '{ns}', {number}, toDateTime('{merged_utc}', 'UTC'), {gone})"
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_the_ledger_names_the_prs_it_holds_for_a_utc_day_tombstoned_ones_too() -> None:
    from server.code.store.index import CodeRepo

    repo = CodeRepo(
        clickhouse_local.LocalCH(
            clickhouse_local.ddl("code_pr_history"),
            _ledger_row(1, "n", "2026-12-01 00:10:00"),
            _ledger_row(2, "n", "2026-12-01 23:50:00"),
            _ledger_row(3, "n", "2026-11-30 23:59:59"),
            _ledger_row(6, "n", "2026-12-02 00:00:00"),
            _ledger_row(4, "n", "2026-12-01 12:00:00", tombstoned=True),
            _ledger_row(5, "other", "2026-12-01 12:00:00"),
        )
    )
    assert await repo.pr_numbers_merged_on("o", "n", date(2026, 12, 1)) == {1, 2, 4}
