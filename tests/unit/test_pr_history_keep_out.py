"""A person erasure's keep-out in a code namespace's change history: a merged change, a
review comment or an issue whose author's login an entry holds is written with its text
empty and one audit row per change and kind of row, its description is not queued for
read-back, and every other author's rows keep their text. Each writer is driven with its
own row builder: the sync, the merged-change walk, the item sync and the two backfill
commands, whose audit rows name the operator who ran them."""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.clients import github as gh
from server.clients.github import GhItem, MergedPR, ReviewComment
from server.code.app import pr_keep_out
from server.code.app.run_links import repo_id_of_entry
from server.code.workers import pr_history as w
from server.erasure.app import speaker_entries
from server.erasure.domain import speaker_match as sm
from server.erasure.domain.person_hash import person_hash
from server.knowledge.app import suppression
from server.knowledge.app.removal_audit import address_sha256
from tests.unit.code_fixtures import repo_config

ORG, NS = "acme", "code-acme-app"
AT = datetime(2026, 12, 1, 10, 0)
CFG = repo_config(
    org=ORG,
    namespace=NS,
    repo="acme/app",
    git_remote="https://github.com/acme/app.git",
    github_token="tok",
)


def _entry(*logins: str) -> sm.SuppressionEntry:
    uids = frozenset(person_hash(ORG, "uid", f"github:{login}") for login in logins)
    return sm.SuppressionEntry(
        entry_id="sx_1",
        erasure_id="er_1",
        reference="",
        person=sm.HashedPerson(ORG, frozenset(), frozenset(), frozenset(), uids=uids),
        retitle_later=False,
        retitled=frozenset(),
        selected={},
        kept_titles=frozenset(),
        decision_reach=None,
        include_naming_decisions=None,
        state="active",
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The namespace keeps out the login `ana-dev`; the audit rows and the actor of each
    write of them, the entry reads and the changes queued for read-back are recorded."""
    state: dict[str, Any] = {
        "audit": [],
        "actors": [],
        "reads": 0,
        "queued": [],
        "entries": [_entry("ana-dev")],
    }

    async def entries(org: str, ns: str) -> tuple[sm.SuppressionEntry, ...]:
        state["reads"] += 1
        return tuple(state["entries"])

    async def emit_many(event: str, **kw: Any) -> None:
        state["audit"].extend(kw["subjects"])
        state["actors"].append(kw["actor"])

    async def enqueue_reads(cfg: Any, prs: list[Any]) -> Any:
        state["queued"].extend(pr.number for pr in prs)
        return type("Queued", (), {"queued": len(prs), "unchanged": 0})()

    async def record_trailers(cfg: Any, prs: list[Any]) -> Any:
        return type("Marks", (), {"written": 0, "ambiguous": 0})()

    monkeypatch.setattr(speaker_entries, "active_entries", entries)
    monkeypatch.setattr(suppression.audit, "emit_many", emit_many)
    monkeypatch.setattr(w.pr_decision_queue, "enqueue_reads", enqueue_reads)
    monkeypatch.setattr(w.run_links, "record_trailers", record_trailers)
    return state


def _pr(number: int, author: str) -> MergedPR:
    return MergedPR(
        number=number,
        title=f"Change {number} by {author}",
        author=author,
        labels=[],
        merge_commit_sha="f" * 40,
        merged_at=AT,
        updated_at=AT,
        files=["a.py"],
        body=f"Description of change {number}, written by {author}.",
    )


def _comments(n: int) -> list[ReviewComment]:
    """A review comment by `ana-dev`, then one by `ben-ops`, on change `n`."""
    return [
        ReviewComment(n * 10 + i, "a.py", 1, who, False, f"comment by {who}", 0, AT)
        for i, who in enumerate(("ana-dev", "ben-ops"))
    ]


def _items() -> list[GhItem]:
    """Issue 3 by `ana-dev`, change 4 by her, issue 5 by `ben-ops`."""
    return [
        GhItem(n, is_pr, "open", "", who, title, [], AT, None, None, AT)
        for n, is_pr, who, title in (
            (3, False, "ana-dev", "Crash on start"),
            (4, True, "ana-dev", "Fix the crash"),
            (5, False, "ben-ops", "Docs typo"),
        )
    ]


def _issue(n: int) -> str:
    return address_sha256(f"https://github.com/acme/app/issues/{n}")


def _change(n: int) -> str:
    return address_sha256(f"https://github.com/acme/app/pull/{n}")


def _repo() -> tuple[AsyncMock, dict[str, list[dict[str, Any]]]]:
    written: dict[str, list[dict[str, Any]]] = {}
    repo = AsyncMock()
    repo.get_state.return_value = "2026-11-30T00:00:00"
    repo.gh_item_titles.return_value = {}
    repo.insert_rows.side_effect = lambda table, rows: written.setdefault(table, []).extend(rows)
    return repo, written


async def test_a_kept_out_authors_change_is_written_without_its_text(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def merged(cfg: Any, since: Any) -> list[MergedPR]:
        return [_pr(7, "ana-dev"), _pr(8, "ben-ops")]

    async def comments(repo: str, token: str, n: int) -> list[ReviewComment]:
        return _comments(n)

    monkeypatch.setattr(w, "_merged_prs", merged)
    monkeypatch.setattr(gh, "pr_review_comments", comments)
    repo, written = _repo()
    result = w.CodePrHistoryResult()
    assert await w._sync_repo(CFG, repo, result, w.KeepOut(CFG, w.WORKER_ACTOR)) is True

    prs = {r["pr_number"]: r for r in written["code_pr_history"]}
    assert (prs[7]["title"], prs[7]["body_excerpt"], prs[7]["lexemes"]) == ("", "", "")
    assert (prs[7]["author"], prs[7]["merge_commit_sha"]) == ("ana-dev", "f" * 40)
    assert prs[8]["title"] == "Change 8 by ben-ops" and prs[8]["body_excerpt"]
    reviews = {(r["pr_number"], r["author"]): r["body"] for r in written["code_pr_reviews"]}
    assert reviews == {
        (7, "ana-dev"): "",
        (7, "ben-ops"): "comment by ben-ops",
        (8, "ana-dev"): "",
        (8, "ben-ops"): "comment by ben-ops",
    }
    # The kept-out change's description is not read back.
    assert world["queued"] == [8]
    # One audit row per change and kind of row a write kept out: the change's own text,
    # then the review comments, each counted under its kind so the list adds them.
    h7, h8 = (address_sha256(f"https://github.com/acme/app/pull/{n}") for n in (7, 8))
    assert [(a["address_sha256"], a["kind"], a["comments"]) for a in world["audit"]] == [
        (h7, "item", 1),
        (h7, "review_comment", 1),
        (h8, "review_comment", 1),
    ]
    assert {(a["entry_id"], a["source_id"], a["reason"]) for a in world["audit"]} == {
        ("sx_1", repo_id_of_entry(CFG), "excluded: person")
    }
    assert "ana-dev" not in str(world["audit"])
    assert world["reads"] == 1


async def test_a_kept_out_authors_issue_is_written_without_its_title(
    world: dict[str, Any],
) -> None:
    keep = w.KeepOut(CFG, w.WORKER_ACTOR)
    rows = [
        {"number": 3, "is_pr": False, "author": "ana-dev", "title": "Crash on start"},
        {"number": 4, "is_pr": True, "author": "ana-dev", "title": "Fix the crash"},
        {"number": 5, "is_pr": False, "author": "ben-ops", "title": "Docs typo"},
    ]
    await keep.blank("code_gh_items", rows)
    assert [r["title"] for r in rows] == ["", "", "Docs typo"]
    await keep.audit()
    # A change's item row holds its own text, as its history row does: one kind.
    assert sorted((a["address_sha256"], a["kind"]) for a in world["audit"]) == sorted(
        [
            (address_sha256("https://github.com/acme/app/issues/3"), "item"),
            (address_sha256("https://github.com/acme/app/pull/4"), "item"),
        ]
    )
    # The rows are audited once: the next audit has nothing to write.
    world["audit"].clear()
    await keep.audit()
    assert world["audit"] == []


async def test_without_a_web_address_each_change_keeps_its_own_audit_rows(
    world: dict[str, Any],
) -> None:
    """An entry whose repository names its host has no web address for a change: each
    change is keyed by the repository id and its number, so no two changes share one
    count."""
    hosted = repo_config(
        org=ORG,
        namespace=NS,
        repo="github.com/acme/app",
        git_remote="https://github.com/acme/app.git",
        github_token="tok",
    )
    assert hosted.pr_source == "github"
    keep = w.KeepOut(hosted, w.WORKER_ACTOR)
    rows = [
        {"number": 3, "is_pr": False, "author": "ana-dev", "title": "Crash on start"},
        {"number": 4, "is_pr": True, "author": "ana-dev", "title": "Fix the crash"},
    ]
    await keep.blank("code_gh_items", rows)
    await keep.audit()
    repo_id = repo_id_of_entry(hosted)
    assert repo_id
    assert sorted(a["address_sha256"] for a in world["audit"]) == sorted(
        address_sha256(f"{repo_id}#{n}") for n in (3, 4)
    )


async def test_after_the_entry_is_removed_the_next_sync_writes_the_text(
    world: dict[str, Any],
) -> None:
    world["entries"] = []
    keep = w.KeepOut(CFG, w.WORKER_ACTOR)
    rows = [
        {"pr_number": 7, "author": "ana-dev", "title": "t", "body_excerpt": "b", "lexemes": "l"}
    ]
    await keep.blank("code_pr_history", rows)
    assert rows[0]["title"] == "t"
    assert await keep.readable([_pr(7, "ana-dev")]) == [_pr(7, "ana-dev")]


async def test_an_entry_read_from_another_forge_reads_no_keep_out(world: dict[str, Any]) -> None:
    other = repo_config(
        org=ORG,
        namespace="code-acme-other",
        repo="gitlab.example/acme/app",
        git_remote="https://gitlab.example/acme/app.git",
    )
    assert other.pr_source != "github"
    keep = pr_keep_out.KeepOut(other, pr_keep_out.WORKER_ACTOR)
    rows = [{"number": 3, "is_pr": False, "author": "ana-dev", "title": "Crash on start"}]
    await keep.blank("code_gh_items", rows)
    assert rows[0]["title"] == "Crash on start" and world["reads"] == 0


async def test_an_unreadable_keep_out_writes_nothing(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def failing(org: str, ns: str) -> tuple[Any, ...]:
        raise ValueError("more than 1,000 active suppression entries")

    monkeypatch.setattr(speaker_entries, "active_entries", failing)
    rows = [{"pr_number": 8, "author": "ben-ops", "title": "t", "body_excerpt": "", "lexemes": ""}]
    with pytest.raises(suppression.SuppressionUnreadable):
        await w.KeepOut(CFG, w.WORKER_ACTOR).blank("code_pr_history", rows)


async def test_a_pass_with_nothing_to_write_reads_no_keep_out(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a sync that found no merged change, or a walk step that read none,
    reads the namespace's keep-out list: the list is read on the first rows to write."""

    async def none_merged(cfg: Any, since: Any) -> list[MergedPR]:
        return []

    async def no_window(*_: Any, **__: Any) -> AsyncIterator[MergedPR]:
        return
        yield

    monkeypatch.setattr(w, "_merged_prs", none_merged)
    monkeypatch.setattr(gh, "merged_prs_window", no_window)
    monkeypatch.setattr(w, "_walked", [])
    monkeypatch.setattr(w, "_searched", {})
    repo, written = _repo()
    keep = w.KeepOut(CFG, w.WORKER_ACTOR)
    assert await w._sync_repo(CFG, repo, w.CodePrHistoryResult(), keep) is True
    repo.get_state.return_value = "2026-12-01"  # the walk's day cursor
    repo.pr_numbers_merged_on.return_value = set()
    assert (await w.walk_window(CFG, repo, months=1, max_prs=2)).prs == 0
    assert world["reads"] == 0 and written == {}


async def test_the_merged_change_walk_writes_a_kept_out_change_without_its_text(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def window(*_: Any, **__: Any) -> AsyncIterator[MergedPR]:
        for pr in (_pr(7, "ana-dev"), _pr(8, "ben-ops")):
            yield pr

    monkeypatch.setattr(gh, "merged_prs_window", window)
    monkeypatch.setattr(w, "_walked", [])
    monkeypatch.setattr(w, "_searched", {})
    repo, written = _repo()
    repo.get_state.return_value = "2026-12-01"  # the walk's day cursor
    repo.pr_numbers_merged_on.return_value = set()
    step = await w.walk_window(CFG, repo, months=1, max_prs=2)
    assert step.prs == 2
    prs = {r["pr_number"]: r for r in written["code_pr_history"]}
    assert (prs[7]["title"], prs[7]["body_excerpt"], prs[7]["lexemes"]) == ("", "", "")
    assert prs[8]["title"] == "Change 8 by ben-ops" and prs[8]["lexemes"]
    assert world["queued"] == [8]
    assert [(a["address_sha256"], a["kind"], a["comments"]) for a in world["audit"]] == [
        (_change(7), "item", 1)
    ]
    assert world["actors"] == [w.WORKER_ACTOR]


async def test_the_item_sync_writes_a_kept_out_authors_items_without_their_title(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def items(*_: Any, **__: Any) -> list[GhItem]:
        return _items()

    async def no_heads(*_: Any) -> dict[int, dict[str, Any]]:
        return {}

    monkeypatch.setattr(w.settings, "code_gh_items_enabled", True)
    monkeypatch.setattr(gh, "github_items_since", items)
    monkeypatch.setattr(w, "_carried_heads", no_heads)
    repo, written = _repo()
    keep = w.KeepOut(CFG, w.WORKER_ACTOR)
    await w._sync_items(CFG, repo, w.CodePrHistoryResult(), keep)
    assert {r["number"]: r["title"] for r in written["code_gh_items"]} == {
        3: "",
        4: "",
        5: "Docs typo",
    }
    assert {r["number"]: r["author"] for r in written["code_gh_items"]}[3] == "ana-dev"
    assert sorted((a["address_sha256"], a["kind"]) for a in world["audit"]) == sorted(
        [(_issue(3), "item"), (_change(4), "item")]
    )


@pytest.fixture
def command(
    world: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> dict[str, list[dict[str, Any]]]:
    """A backfill command's world: the entry is CFG, two changes wait for their review
    comments, the operator is `dana`; the rows each table was written."""
    import getpass

    from server.cli import code_prs
    from server.code.store import index

    repo, written = _repo()
    repo._ch = AsyncMock()
    repo._ch.query_all.return_value = [{"pr_number": 7}, {"pr_number": 8}]

    async def connected(*_: Any) -> None:
        return None

    async def comments(repo: str, token: str, n: int) -> list[ReviewComment]:
        return _comments(n)

    async def items(*_: Any, **__: Any) -> list[GhItem]:
        return _items()

    monkeypatch.setattr(code_prs, "_repo_cfg", lambda _args: CFG)
    monkeypatch.setattr(code_prs, "connect_code_plane", connected)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(index, "CodeRepo", lambda: repo)
    monkeypatch.setattr(gh, "pr_review_comments", comments)
    monkeypatch.setattr(gh, "github_items_since", items)
    monkeypatch.setattr(getpass, "getuser", lambda: "dana")
    return written


async def test_backfill_reviews_writes_a_kept_out_authors_comments_without_text(
    world: dict[str, Any], command: dict[str, list[dict[str, Any]]]
) -> None:
    from server.cli import code_prs

    assert await code_prs._backfill_reviews(SimpleNamespace(prs=10)) == 0
    bodies = {(r["pr_number"], r["author"]): r["body"] for r in command["code_pr_reviews"]}
    assert bodies == {
        (7, "ana-dev"): "",
        (7, "ben-ops"): "comment by ben-ops",
        (8, "ana-dev"): "",
        (8, "ben-ops"): "comment by ben-ops",
    }
    assert [(a["address_sha256"], a["kind"]) for a in world["audit"]] == [
        (_change(7), "review_comment"),
        (_change(8), "review_comment"),
    ]
    assert set(world["actors"]) == {"cli:dana"}


async def test_backfill_items_writes_a_kept_out_authors_items_without_their_title(
    world: dict[str, Any], command: dict[str, list[dict[str, Any]]]
) -> None:
    from server.cli import code_prs

    args = SimpleNamespace(since="2026-11-01T00:00:00", pages=1)
    assert await code_prs._backfill_items(args) == 0
    assert [r["title"] for r in command["code_gh_items"]] == ["", "", "Docs typo"]
    assert sorted((a["address_sha256"], a["kind"]) for a in world["audit"]) == sorted(
        [(_issue(3), "item"), (_change(4), "item")]
    )
    assert world["actors"] == ["cli:dana"]
