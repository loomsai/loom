"""The code side of `run.intent`: what a change touches in the index and who calls it,
in the run's repository and in the other members of its groups, keyed by each caller's
own repository. The code store is a fake holding symbols and call edges per namespace."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.symbol import radius

APP, LIB, HIDDEN = "code-acme-app", "code-acme-lib", "code-acme-hidden"
TAGS = {APP: "repo:aaaaaaaaaa", LIB: "repo:bbbbbbbbbb", HIDDEN: "repo:cccccccccc"}
LIMIT = 200


def _edge(
    caller: str, path: str, callee: str, callee_id: str, caller_id: str = ""
) -> dict[str, Any]:
    return {
        "from_symbol_id": caller_id or f"id:{caller}",
        "from_qualified_name": caller,
        "to_symbol_id": callee_id,
        "to_qualified_name": callee,
        "path": path,
        "line": 1,
        "tier": "treesitter",
        "edge_kind": "calls",
    }


class _Repo:
    """Each namespace's symbols `{name: [(id, path), ...]}` and its call edges, the
    definitions a diff touches, and the files each diff read left out."""

    def __init__(self) -> None:
        self.symbols: dict[str, dict[str, list[tuple[str, str]]]] = {
            APP: {
                "pkg.Invoice": [("app:inv", "billing/models.py")],
                "pkg.total": [("app:tot", "")],
            },
            LIB: {"pkg.Invoice": [("lib:inv", "lib/invoice.py")]},
            HIDDEN: {"pkg.Invoice": [("hid:inv", "x.py")]},
        }
        self.touched = [
            {"qualified_name": "pkg.Invoice", "path": "billing/models.py", "symbol_id": "app:inv"}
        ]
        self.skipped: list[frozenset[str]] = []
        self.edges: dict[str, list[dict[str, Any]]] = {
            APP: [
                _edge("api.create", "billing/api.py", "pkg.Invoice", "app:inv"),
                _edge("api.list", "billing/api.py", "pkg.Invoice", "app:inv"),
                # A seed calling a seed is the change itself, not its radius.
                _edge("pkg.Invoice", "billing/models.py", "pkg.Invoice", "app:inv", "app:inv"),
            ],
            LIB: [_edge("svc.use", "svc/use.py", "pkg.Invoice", "lib:inv")],
            HIDDEN: [_edge("h.use", "h.py", "pkg.Invoice", "hid:inv")],
        }

    async def symbol_ids_for_names(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, list[str]]:
        held = self.symbols.get(ns, {})
        return {n: [i for i, _ in held[n]] for n in names if n in held}

    async def symbols_by_ids(self, org: str, ns: str, ids: list[str]) -> list[dict[str, Any]]:
        held = self.symbols.get(ns, {})
        return [
            {"qualified_name": n, "path": p, "symbol_id": i}
            for n, defs in held.items()
            for i, p in defs
            if i in ids
        ]

    async def edges_for_symbols(
        self, org: str, ns: str, frontier: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        rows = [e for e in self.edges.get(ns, []) if e["to_symbol_id"] in frontier]
        return rows[: kw["limit"]]


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> _Repo:
    """One fake store for every CodeRepo(); APP and LIB are one group, and the caller
    reads every member but HIDDEN."""
    fake = _Repo()
    group = SimpleNamespace(repo_group="acme", members=(APP, LIB, HIDDEN))

    async def groups(org: str) -> tuple[Any, ...]:
        return (group,)

    async def readable(org: str, ns: str) -> str:
        return "" if ns == HIDDEN else ns

    async def touch(
        repo: Any,
        org: str,
        ns: str,
        files: list[str],
        diff: str,
        overlay: Any,
        *,
        exclude_paths: frozenset[str],
    ) -> Any:
        assert ns == APP and overlay is None
        fake.skipped.append(exclude_paths)
        rows = [r for r in fake.touched if r["path"] not in exclude_paths]
        return SimpleNamespace(touched_rows=rows)

    monkeypatch.setattr(radius, "CodeRepo", lambda: fake)
    monkeypatch.setattr(radius, "org_groups", groups)
    monkeypatch.setattr(radius, "readable_repo_namespace", readable)
    monkeypatch.setattr(radius, "namespace_repo_tag", lambda org, ns: TAGS[ns])
    monkeypatch.setattr(radius, "diff_touch", touch)
    return fake


def _generated(path: str) -> bool:
    return path.startswith("gen/")


async def _read(
    paths: list[str], symbols: list[str], diff: str = "", *, names: int = 50
) -> radius.Radius:
    return await radius.intent_radius(
        "o", APP, paths, symbols, diff, caller_limit=LIMIT, name_limit=names, excluded=_generated
    )


DIFF = "+++ b/billing/models.py\n@@ -1 +1 @@\n+++ b/gen/api_pb2.py\n@@ -1 +1 @@\n"


@pytest.mark.asyncio
async def test_a_diff_seeds_the_definitions_it_touches(repo: _Repo) -> None:
    got = await _read(["billing/models.py"], [], DIFF)
    assert got.touched == [("pkg.Invoice", "billing/models.py")]
    assert ("aaaaaaaaaa", "billing/api.py", "pkg.Invoice") in got.callers
    assert not got.capped


@pytest.mark.asyncio
async def test_a_diffs_excluded_file_is_read_as_if_the_diff_did_not_name_it(
    repo: _Repo,
) -> None:
    """A regenerated file's definitions seed no caller read, so their callers never fill
    the read's limit before the callers of the hand-written change."""
    repo.touched.insert(
        0, {"qualified_name": "api_pb2.Msg", "path": "gen/api_pb2.py", "symbol_id": "app:msg"}
    )
    repo.edges[APP] = [
        *(_edge(f"api.f{i}", f"api/f{i}.py", "api_pb2.Msg", "app:msg") for i in range(LIMIT)),
        _edge("api.create", "billing/api.py", "pkg.Invoice", "app:inv"),
    ]
    got = await _read(["billing/models.py"], [], DIFF)
    assert repo.skipped == [frozenset({"gen/api_pb2.py"})]
    assert got.touched == [("pkg.Invoice", "billing/models.py")]
    assert [c for c in got.callers if c[0] == "aaaaaaaaaa"] == [
        ("aaaaaaaaaa", "billing/api.py", "pkg.Invoice")
    ]
    assert not got.capped


@pytest.mark.asyncio
async def test_declared_names_resolve_to_their_definitions(repo: _Repo) -> None:
    got = await _read([], ["pkg.Invoice", "pkg.total", "pkg.nowhere"])
    assert got.touched == [
        ("pkg.Invoice", "billing/models.py"),
        ("pkg.total", ""),
        ("pkg.nowhere", ""),
    ]


@pytest.mark.asyncio
async def test_a_declared_definition_in_an_excluded_file_seeds_no_caller(repo: _Repo) -> None:
    """A name defined only in an excluded file is left out; one also defined in another
    file is placed there, and only that definition's callers are read."""
    repo.symbols[APP]["pkg.Invoice"].insert(0, ("app:gen", "gen/invoice.py"))
    repo.symbols[APP]["api_pb2.Msg"] = [("app:msg", "gen/api_pb2.py")]
    repo.edges[APP] += [
        _edge("gen.use", "gen/use.py", "pkg.Invoice", "app:gen"),
        _edge("api.send", "billing/send.py", "api_pb2.Msg", "app:msg"),
    ]
    got = await _read([], ["api_pb2.Msg", "pkg.Invoice"])
    assert got.touched == [("pkg.Invoice", "billing/models.py")]
    assert [c for c in got.callers if c[0] == "aaaaaaaaaa"] == [
        ("aaaaaaaaaa", "billing/api.py", "pkg.Invoice")
    ]


@pytest.mark.asyncio
async def test_a_name_past_the_limit_seeds_no_caller(repo: _Repo) -> None:
    repo.edges[APP].append(_edge("api.sum", "billing/sum.py", "pkg.total", "app:tot"))
    got = await _read([], ["pkg.Invoice", "pkg.total"], names=1)
    assert got.touched == [("pkg.Invoice", "billing/models.py")]
    assert all(called == "pkg.Invoice" for _, _, called in got.callers), got.callers


@pytest.mark.asyncio
async def test_group_members_tag_their_callers_with_their_own_repository(repo: _Repo) -> None:
    got = await _read([], ["pkg.Invoice"])
    assert got.callers == [
        ("aaaaaaaaaa", "billing/api.py", "pkg.Invoice"),
        ("bbbbbbbbbb", "svc/use.py", "pkg.Invoice"),
    ]


@pytest.mark.asyncio
async def test_the_callers_stop_at_their_limit(repo: _Repo) -> None:
    repo.edges[APP] = [
        _edge(f"api.f{i}", f"api/f{i}.py", "pkg.Invoice", "app:inv") for i in range(250)
    ]
    got = await _read([], ["pkg.Invoice"])
    assert len(got.callers) == LIMIT
    assert got.capped


@pytest.mark.asyncio
async def test_callers_depth1_leaves_out_a_seed_calling_a_seed(repo: _Repo) -> None:
    from server.code.app.symbol.edges import callers_depth1

    rows, capped = await callers_depth1(repo, "o", APP, ["app:inv"])  # type: ignore[arg-type]
    assert sorted(r["from_qualified_name"] for r in rows) == ["api.create", "api.list"]
    assert not capped
    assert await callers_depth1(repo, "o", APP, []) == ([], False)  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_callers_depth1_is_cut_when_it_binds_only_some_seeds(repo: _Repo) -> None:
    """The edge read binds the first `EDGE_READ_IDS_MAX` seeds: the callers of the others
    are not read, so the answer is a floor."""
    from server.code.app.symbol.edges import callers_depth1
    from server.code.store.index.edges import EDGE_READ_IDS_MAX

    seeds = ["app:inv", *(f"app:{i}" for i in range(EDGE_READ_IDS_MAX))]
    rows, capped = await callers_depth1(repo, "o", APP, seeds)  # type: ignore[arg-type]
    assert rows and capped
    _, capped = await callers_depth1(repo, "o", APP, seeds[:EDGE_READ_IDS_MAX])  # type: ignore[arg-type]
    assert not capped


MERGED = datetime(2030, 1, 2, 3, 4, 5)


class _Ledger:
    """The PR ledger: the base's merge time, and the PRs merged after a time, the newest
    first."""

    def __init__(self, landed: int, prs: list[dict[str, Any]] | None = None) -> None:
        self.landed = landed
        self.prs = prs or [
            {"pr_number": 812, "merged_at": MERGED, "files": ["src/a.py", "src/other.py"]},
            {"pr_number": 800, "merged_at": MERGED, "files": ["src/b.py"]},
        ]
        self.windows: list[dict[str, Any]] = []

    async def newest_merge_among(self, org: str, ns: str, shas: list[str]) -> int:
        return self.landed

    async def prs_touching_in_window(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        self.windows.append(kw)
        asked = set(kw["paths"])
        return [pr for pr in self.prs if asked & set(pr["files"])][: kw["limit"]]

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return "f" * 40


@pytest.fixture
def pr_history(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """PR history on; the mirror's coverage records what it is asked."""
    coverage: list[tuple[Any, ...]] = []

    async def mirror(cfg: Any, *, clone: bool) -> tuple[str, str]:
        return "/mirror.git", ""

    async def covered(*args: Any) -> dict[str, Any]:
        coverage.append(args)
        return {"paths_changed_overlap": ["src/a.py"]}

    monkeypatch.setattr(radius.settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(radius, "history_dir", mirror)
    monkeypatch.setattr(radius, "commit_coverage", covered)
    monkeypatch.setattr(radius, "repo_for_namespace", lambda org, ns: object())
    return coverage


@pytest.mark.asyncio
async def test_trunk_changes_list_the_prs_merged_after_the_base(
    monkeypatch: pytest.MonkeyPatch, pr_history: list[tuple[Any, ...]]
) -> None:
    landed = int(datetime(2030, 1, 1, 9, 0, 0, tzinfo=UTC).timestamp())
    ledger = _Ledger(landed)
    monkeypatch.setattr(radius, "CodeRepo", lambda: ledger)
    got = await radius.trunk_changes("o", APP, "a" * 40, ["src/a.py", "src/b.py"])
    assert got == [
        {"path": "src/a.py", "pr_number": 812, "merged_at": "2030-01-02T03:04:05Z"},
        {"path": "src/b.py", "pr_number": 800, "merged_at": "2030-01-02T03:04:05Z"},
    ]
    (window,) = ledger.windows
    # One second past the base's own merge, naive UTC: the base's PR is not listed.
    assert window["after"] == datetime(2030, 1, 1, 9, 0, 1)
    assert window["after"].tzinfo is None
    assert (window["paths"], window["dirs"]) == (["src/a.py", "src/b.py"], [])
    assert pr_history == []


@pytest.mark.asyncio
async def test_trunk_changes_read_a_long_path_list_a_slice_at_a_time(
    monkeypatch: pytest.MonkeyPatch, pr_history: list[tuple[Any, ...]]
) -> None:
    """A PR read by two slices of the paths is listed once, the newest PR first."""
    paths = [f"src/{i:04d}/".ljust(512, "p") for i in range(450)]
    first, last = paths[0], paths[-1]
    ledger = _Ledger(
        int(datetime(2030, 1, 1, tzinfo=UTC).timestamp()),
        [
            {"pr_number": 900, "merged_at": datetime(2030, 1, 3), "files": [last]},
            {"pr_number": 812, "merged_at": MERGED, "files": [first, last]},
        ],
    )
    monkeypatch.setattr(radius, "CodeRepo", lambda: ledger)
    got = await radius.trunk_changes("o", APP, "a" * 40, paths)
    assert len(ledger.windows) > 1
    assert [(c["pr_number"], c["path"]) for c in got] == [(900, last), (812, first), (812, last)]
    got = await radius.trunk_changes("o", APP, "a" * 40, paths, limit=2)
    assert [(c["pr_number"], c["path"]) for c in got] == [(900, last), (812, first)]


@pytest.mark.asyncio
async def test_a_base_the_ledger_does_not_hold_falls_to_the_mirror(
    monkeypatch: pytest.MonkeyPatch, pr_history: list[tuple[Any, ...]]
) -> None:
    ledger = _Ledger(0)
    monkeypatch.setattr(radius, "CodeRepo", lambda: ledger)
    got = await radius.trunk_changes("o", APP, "a" * 40, ["src/a.py"])
    assert got == [{"path": "src/a.py", "pr_number": 0, "merged_at": ""}]
    assert ledger.windows == []
    assert pr_history == [("/mirror.git", "a" * 40, "f" * 40, [], ["src/a.py"], "")]
