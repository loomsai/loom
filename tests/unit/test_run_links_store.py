"""`loom.code_run_links` statements on clickhouse-local against the production table: the
per-run aggregation answers the same in every insert order, a trailer marker never
replaces an explicit one, `moved` hides a pending row, the pending scan's cursor and
partition pruning, and the PR readers the resolver adds to `code_gh_items` and
`code_pr_history`."""

from __future__ import annotations

import itertools
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.app import run_links
from server.code.domain.run_links import TRAILER_MARKER_VERSION, CommitRef, RunRef
from server.code.store import run_links as store
from server.code.store.index import CodeRepo
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run
from tests.unit.schema_ddl import column_names

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG, REPO = "o", "abc1234567"
A, B, C = "a" * 40, "b" * 40, "c" * 40
# Inside the pending scan's 30 days, whenever the test runs.
NOW = datetime.now(UTC).replace(tzinfo=None, microsecond=0) - timedelta(hours=1)


def _row(pr: int, sha: str, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "org": ORG,
        "repo_id": REPO,
        "pr_number": pr,
        "namespace": "ns",
        "run_id": "r1",
        "sha": sha,
        "agent": "claude",
        "user_id": "-",
        "session_id": "s1",
        "actor": "human:ana@x.io",
        "source_class": "asserted",
        "client": "claude-code",
        "presence": "on",
        "repo_name": "acme/widgets",
        "branch": "feat/x",
        "subject": "",
        "committed_at": None,
        "state": "linked",
        "source": "explicit",
        "merged": False,
        "merge_sha": "",
        "merged_at": None,
        "recorded_at": NOW,
        "resolved_at": None,
        "version": 100,
    }
    return row | over


async def _insert_each(
    ch: KeptCH, rows: list[dict[str, Any]], table: str = "code_run_links"
) -> None:
    """Each row in its own INSERT, so each lands in its own part, in one local process."""
    statements = []
    for r in rows:
        cols = ", ".join(r)
        data = json.dumps(r, default=str)
        statements.append(
            f"INSERT INTO loom.{table} ({cols}) SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
        )
    await ch.execute(";\n".join(statements))


def test_the_row_builder_names_every_column_of_code_run_links() -> None:
    assert list(store.RUN_LINK_COLUMNS) == column_names("code_run_links")


@pytest.mark.asyncio
async def test_a_runs_group_on_a_pr_answers_the_same_in_every_insert_order(
    tmp_path: Path,
) -> None:
    """An explicit marker, the trailer marker that shares its key, and two commit rows of
    one run on one PR: every order of their inserts gives the same answer, and the trailer
    row's empty person, client and presence never win."""
    ch = KeptCH(tmp_path, ddl("code_run_links"))
    trailer = dict(actor="", client="", presence="off", version=TRAILER_MARKER_VERSION)
    group = [
        _row(0, "", source="explicit", version=200),
        _row(0, "", source="trailer", **trailer),
        _row(0, A, source="branch", actor="human:bob@x.io", client="codex", version=300),
        _row(0, B, source="sha", version=400),
    ]
    orders = list(itertools.permutations(group))
    rows = [{**r, "pr_number": pr} for pr, order in enumerate(orders, start=1) for r in order]
    await _insert_each(ch, rows)
    answers = await store.for_prs(ch, ORG, REPO, list(range(1, len(orders) + 1)))
    assert len(answers) == len(orders) == 24
    for got in answers:
        # Under FINAL the explicit marker (a clock version) replaces the trailer one.
        assert sorted(got["link_sources"]) == ["branch", "explicit", "sha"]
        assert (got["link_actor"], got["link_client"], got["link_presence"]) == (
            "human:ana@x.io",
            "claude-code",
            "on",
        )


@pytest.mark.asyncio
async def test_an_explicit_marker_replaces_a_trailer_one_and_alone_a_trailer_reads_off(
    tmp_path: Path,
) -> None:
    ch = KeptCH(tmp_path, ddl("code_run_links"))
    trailer = dict(source="trailer", actor="", client="", presence="off", version=1)
    await _insert_each(ch, [_row(1, "", **trailer), _row(1, "", source="explicit", version=9)])
    await _insert_each(ch, [_row(2, "", **trailer)])
    await _insert_each(ch, [_row(3, "", version=9), _row(3, A, presence="off", version=10)])
    one, two, three = await store.for_prs(ch, ORG, REPO, [1, 2, 3])
    assert (one["link_sources"], one["link_presence"]) == (["explicit"], "on")
    assert (two["link_sources"], two["link_actor"], two["link_presence"]) == (
        ["trailer"],
        "",
        "off",
    )
    assert three["link_presence"] == "off"


@pytest.mark.asyncio
async def test_direct_pushes_are_one_row_per_run(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("code_run_links"))
    direct = dict(state="direct", source="direct")
    await _insert_each(
        ch,
        [
            _row(0, A, **direct),
            _row(0, B, **direct),
            _row(0, C, run_id="r2", **direct),
            _row(0, "f" * 40, run_id="r3", state="pending", source=""),
        ],
    )
    got = await store.direct_for_shas(ch, ORG, REPO, [A, B, C, "f" * 40])
    assert [(r["run_id"], r["link_sources"]) for r in got] == [
        ("r1", ["direct"]),
        ("r2", ["direct"]),
    ]


@pytest.mark.asyncio
async def test_moved_hides_the_pending_row_and_the_cursor_is_a_tuple(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("code_run_links"))
    pending = dict(state="pending", source="")
    await _insert_each(
        ch,
        [
            _row(0, A, **pending),
            _row(0, B, **pending),
            _row(0, C, run_id="r0", **pending),
            _row(0, A, state="moved", version=200),
        ],
    )
    rows = await store.pending(ch, ORG, REPO, None)
    assert [(r["run_id"], r["sha"]) for r in rows] == [("r0", C), ("r1", B)]
    after = await store.pending(ch, ORG, REPO, (NOW, "ns", "r0", C))
    assert [(r["run_id"], r["sha"]) for r in after] == [("r1", B)]
    assert await store.pending(ch, ORG, REPO, (NOW, "ns", "r1", B)) == []


@pytest.mark.asyncio
async def test_the_link_set_keeps_the_calls_shas_and_markers_past_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A run's pending commits come after the rows `record` must see: the call's shas and
    the run's markers, so a held sha is never missed however many commits the run has."""
    ch = KeptCH(tmp_path, ddl("code_run_links"))
    pending = dict(state="pending", source="")
    d, e = "d" * 40, "e" * 40
    await _insert_each(
        ch,
        [
            _row(0, A, recorded_at=NOW - timedelta(hours=3), **pending),
            _row(0, B, recorded_at=NOW - timedelta(hours=2), **pending),
            _row(0, C, **pending),
            _row(0, d, state="direct", source="direct"),
            _row(0, e, state="moved", source="", version=200),
            _row(5, "", source="trailer", version=1),
            _row(0, "f" * 40, run_id="r2", **pending),
        ],
    )

    async def read(shas: list[str], *, pending: bool) -> list[tuple[int, str, str]]:
        rows = await store.link_set(ch, ORG, REPO, "ns", "r1", shas, pending=pending)
        return [(r["pr_number"], r["sha"], r["state"]) for r in rows]

    assert await read([C, d, e], pending=False) == [
        (5, "", "linked"),
        (0, C, "pending"),
        (0, d, "direct"),
    ]
    assert await read([], pending=True) == [
        (5, "", "linked"),
        (0, A, "pending"),
        (0, B, "pending"),
        (0, C, "pending"),
    ]
    monkeypatch.setattr(store, "RUN_LINKS_LIMIT", 3)
    assert await read([C], pending=True) == [
        (5, "", "linked"),
        (0, C, "pending"),
        (0, A, "pending"),
    ]


@pytest.mark.asyncio
async def test_the_pending_scan_reads_only_the_recent_partitions(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("code_run_links"))
    old = NOW - timedelta(days=120)
    pending = dict(state="pending", source="")
    await _insert_each(ch, [_row(0, A, **pending), _row(0, B, recorded_at=old, **pending)])
    seen: list[tuple[str, dict[str, Any]]] = []

    class Capture(KeptCH):
        async def query_all(self, sql: str, params: Any = None, *, settings: Any = None) -> Any:
            seen.append((sql, params, settings or {}))
            return await super().query_all(sql, params, settings=settings)

    rows = await store.pending(Capture(tmp_path), ORG, REPO, None)
    assert [r["sha"] for r in rows] == [A]
    ((sql, params, settings),) = seen
    explain = f"EXPLAIN indexes = 1 {sql.strip()}"
    if settings:
        explain += " SETTINGS " + ", ".join(f"{k} = {v}" for k, v in settings.items())
    plan = "\n".join(line["explain"] for line in run([], explain, params, path=tmp_path))
    # The old month's part is pruned before FINAL reads (by the min-max index on the
    # partition key, then by the partition key itself).
    pruning = plan.split("Min-Max", 1)[1].split("PrimaryKey", 1)[0]
    assert "Condition: true" not in pruning and "Parts: 1/2" in pruning, plan
    assert "Parts: 1 | Granules: 1" in plan, plan


@pytest.mark.asyncio
async def test_every_version_record_and_a_pass_write_keeps_the_first_recorded_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = KeptCH(tmp_path, ddl("code_run_links"))
    monkeypatch.setattr("server.code.app.run_links.get_client", lambda: ch)
    monkeypatch.setattr(run_links, "trunk_namespace_of", lambda org, ns: ns)
    monkeypatch.setattr(run_links, "repo_id_of_entry", lambda cfg: REPO)

    async def no_mirror(cfg: Any) -> str:
        return ""

    monkeypatch.setattr("server.code.app.index.mirrors.dir_on_disk", no_mirror)
    run = RunRef(
        org=ORG,
        namespace="ns",
        run_id="r1",
        agent="claude",
        user_id="-",
        session_id="s1",
        actor="human:ana@x.io",
        client="claude-code",
        presence="on",
        repo_id=REPO,
        repo_name="acme/widgets",
        branch="feat/x",
    )
    a = CommitRef(sha=A, branch="", subject="Add x", committed_at=None)
    b = CommitRef(sha=B, branch="feat/y", subject="Add y", committed_at=None)
    assert await run_links.record(run, [a, b], None) == 2
    held = await store.link_set(ch, ORG, REPO, "ns", "r1", [A, B], pending=False)
    first = {r["sha"]: r["recorded_at"] for r in held}
    # A replay writes no second version of a held sha.
    assert await run_links.record(run, [a], None) == 0
    # The run names its PR: A, on its branch, moves to it; B waits for the resolver.
    await run_links.record(run, [], 7)
    await run_links.resolve_pending(_TRUNK, _BranchLedger({"feat/y": 9}), _Result())
    # Every version the local processes' merges left, and the live one of each key.
    rows = await ch.query_all(
        "SELECT pr_number, sha, state, recorded_at, _partition_id AS part "
        "FROM loom.code_run_links ORDER BY pr_number, sha, version"
    )
    live = await ch.query_all("SELECT pr_number, sha, state FROM loom.code_run_links FINAL")
    assert {(r["pr_number"], r["sha"], r["state"]) for r in live} == {
        (0, A, "moved"),
        (7, A, "linked"),
        (7, "", "linked"),
        (0, B, "moved"),
        (9, B, "linked"),
    }
    for sha in (A, B):
        versions = [r for r in rows if r["sha"] == sha]
        assert {r["recorded_at"] for r in versions} == {first[sha]}
        assert len({r["part"] for r in versions}) == 1
    assert await store.pending(ch, ORG, REPO, None) == []
    linked = await store.for_run(ch, ORG, "ns", "r1", REPO)
    assert await store.for_run(ch, ORG, "ns", "r1", "") == linked
    assert {(r["pr_number"], r["sha"]) for r in linked} == {(7, A), (7, ""), (9, B)}


_TRUNK = type(
    "Cfg",
    (),
    {
        "org": ORG,
        "namespace": "code-acme",
        "repo": "acme/widgets",
        "git_remote": "",
        "git_branch": "main",
        "label": "acme/widgets",
    },
)()


class _Result:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.links_resolved = 0
        self.links_pending = 0
        self.trailers_ambiguous = 0


class _BranchLedger:
    """The resolver's CodeRepo readers over a ledger of one merged PR a branch."""

    def __init__(self, prs: dict[str, int]) -> None:
        self.prs = prs
        self.state: dict[str, str] = {}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.state[key] = value

    async def prs_by_head_refs(self, org: str, ns: str, branches: Any, since: Any) -> Any:
        merged = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)
        return [
            {"pr_number": n, "branch_key": b, "merged_at": merged}
            for b, n in self.prs.items()
            if b in branches
        ]

    async def prs_by_head_sha(self, org: str, ns: str, shas: Any) -> dict[str, set[int]]:
        return {}

    async def pr_merges(self, org: str, ns: str, *, prs: Any, shas: Any) -> list[Any]:
        return []


@pytest.mark.asyncio
async def test_the_resolvers_pr_readers_run_on_the_ledger_tables(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("code_gh_items"), ddl("code_pr_history"))
    ns, at = "code-acme", datetime(2030, 3, 1, 12, 0, 0)
    item = dict(org=ORG, namespace=ns, opened_at=at, updated_at=at, head_sha=A)
    await _insert_each(
        ch,
        [
            {**item, "number": 31, "is_pr": True},
            {**item, "number": 32, "is_pr": False},  # an issue never has a head
            {**item, "number": 33, "is_pr": True, "tombstoned_at": at},
        ],
        table="code_gh_items",
    )
    pr = dict(org=ORG, namespace=ns, merged_at=at, head_ref="Feat/X", merge_commit_sha=B)
    await _insert_each(
        ch,
        [
            {**pr, "pr_number": 8},
            {**pr, "pr_number": 9, "merged_at": at - timedelta(days=40)},
            {**pr, "pr_number": 10, "tombstoned_at": at},
            {**pr, "pr_number": 11, "head_ref": "other", "merge_commit_sha": C},
        ],
        table="code_pr_history",
    )
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    assert await repo.prs_by_head_sha(ORG, ns, [A, C]) == {A: {31}}
    refs = await repo.prs_by_head_refs(ORG, ns, ["feat/x"], at - timedelta(days=1))
    assert [(r["pr_number"], r["branch_key"], r["merge_commit_sha"]) for r in refs] == [
        (8, "feat/x", B)
    ]
    merges = await repo.pr_merges(ORG, ns, prs=[8], shas=[C])
    assert sorted((m["pr_number"], m["merge_commit_sha"], m["head_ref"]) for m in merges) == [
        (8, B, "Feat/X"),
        (11, C, "other"),
    ]
    assert [m["pr_number"] for m in await repo.pr_merges(ORG, ns, prs=[], shas=[C])] == [11]
    assert [m["pr_number"] for m in await repo.pr_merges(ORG, ns, prs=[11], shas=[])] == [11]


@pytest.mark.asyncio
async def test_merge_facts_by_pr_number_read_only_the_numbers_granules(tmp_path: Path) -> None:
    """`run.get` and a run's report bind PR numbers alone: the read is a key range of the
    namespace's ledger, not all of it (the merge commit is no key column)."""
    ns, cols = "code-acme", "org, namespace, pr_number, merged_at, merge_commit_sha"
    ch = KeptCH(tmp_path, ddl("code_pr_history"))
    await ch.execute(
        ";\n".join(
            f"INSERT INTO loom.code_pr_history ({cols}) SELECT '{ORG}', '{ns}', "
            f"number + {k * 20_000}, toDateTime('2030-03-01 12:00:00'), repeat('b', 40) "
            "FROM numbers(20000)"
            for k in range(3)
        )
    )
    seen: list[tuple[str, Any]] = []

    class Capture(KeptCH):
        async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
            seen.append((sql, params))
            return await super().query_all(sql, params)

    repo = CodeRepo(Capture(tmp_path))  # type: ignore[arg-type]
    merges = await repo.pr_merges(ORG, ns, prs=[9, 8], shas=[])
    assert sorted(m["pr_number"] for m in merges) == [8, 9]
    ((sql, params),) = seen
    assert "merge_commit_sha IN" not in sql
    plan = "\n".join(
        line["explain"]
        for line in run([], f"EXPLAIN indexes = 1 {sql.strip()}", params, path=tmp_path)
    )
    key = plan.split("PrimaryKey", 1)[1]
    assert "pr_number in" in key, plan
    granules = re.search(r"Granules: (\d+)/(\d+)", key)
    assert granules is not None, plan
    read, total = map(int, granules.groups())
    assert read < total, plan
