"""A review brief spreads its reads one per changed file and names the definitions it
left out.

The repository here is made up: a Python service with one large module whose definitions
sort first by path and two small ones after it, and C++ plugins where a case needs C++
registrations. A cut in path order reads the large module alone; the brief takes one
definition per file before a second from any.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index import review_brief as rb
from server.code.app.index import review_brief_build
from server.code.domain.index.test_gate import is_test_path
from server.code.domain.spread import round_robin_by_file

ORG, NS = "acme", "code-shop"
SHA = "a" * 40
PARENT = "b" * 40

LEDGER, MAILER, ROUTES = "billing/ledger.py", "notify/mailer.py", "web/routes.py"
# (path, qualified name, start line, hop-1 call sites): the ledger's sixty methods sort
# before every other file's definitions, the most-called last
TOUCHED = [
    *((LEDGER, f"billing.ledger.Ledger.entry_{i:02}", 10 * i + 1, i) for i in range(60)),
    (MAILER, "notify.mailer.send", 5, 3),
    (MAILER, "notify.mailer.render", 20, 9),
    (ROUTES, "web.routes.index", 3, 1),
    (ROUTES, "web.routes.checkout", 14, 12),
    (ROUTES, "web.routes.health", 30, 0),
]


def _diff(paths: tuple[str, ...]) -> str:
    return "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -4 +4 @@\n-    old = 1\n+    new = 2\n"
        for p in paths
    )


class _Repo:
    """The index of the made-up service; records the reads the symbols section makes."""

    def __init__(
        self,
        touched: list[tuple[str, str, int, int]] = TOUCHED,
        lines: dict[str, int] | None = None,
    ) -> None:
        self.touched = touched
        self.lines = lines or {}  # a definition's extent in lines, six when not named
        self.function_reads: list[dict[str, Any]] = []
        self.caller_reads: list[dict[str, str]] = []
        self.stats_reads: list[list[str]] = []

    async def file_rows_for_paths(
        self, org: str, ns: str, paths: list[str]
    ) -> dict[str, dict[str, Any]]:
        return {p: {"lang": "python", "index_error": ""} for p in paths}

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str], **kw: Any
    ) -> list[dict[str, Any]]:
        self.function_reads.append({"paths": list(paths), **kw})
        return [
            {
                "symbol_id": f"id:{name}",
                "path": path,
                "qualified_name": name,
                "kind": "function",
                "tier": "treesitter",
                "start_line": line,
                "end_line": line + self.lines.get(name, 6) - 1,
            }
            for path, name, line, _ in self.touched
            if path in paths
        ]

    async def caller_counts(
        self, org: str, ns: str, definitions: dict[str, str]
    ) -> dict[str, dict[str, int]]:
        self.caller_reads.append(dict(definitions))
        callers = {name: n for _, name, _, n in self.touched}  # a function the PR adds: none
        return {d: {"call_sites": callers.get(d.removeprefix("id:"), 0)} for d in definitions}

    async def symbol_stats(self, org: str, ns: str, ids: list[str]) -> dict[str, dict[str, Any]]:
        self.stats_reads.append(list(ids))
        return {}

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return ""


class _Calls:
    """The ops the brief fans out to, each with a settled answer; records every call."""

    def __init__(
        self,
        touched: list[tuple[str, str, int, int]] = TOUCHED,
        left_out: int = 0,
        added: tuple[tuple[str, str, int], ...] = (),
        lines: dict[str, int] | None = None,
    ) -> None:
        self.touched = touched
        self.left_out = left_out
        self.added = added  # functions an open PR adds: (path, name, line)
        self.lines = lines or {}  # as `_Repo`'s
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def __call__(self, op: str, body: dict[str, Any]) -> dict[str, Any]:
        self.calls.append((op, body))
        if op == "code.impact":
            return {
                "touched_symbols": [
                    *(
                        {
                            "qualified_name": n,
                            "path": p,
                            "start_line": line,
                            "end_line": line + self.lines.get(n, 6) - 1,
                            "tier": "treesitter",
                            "symbol_id": f"id:{n}",
                        }
                        for p, n, line, _ in self.touched
                    ),
                    *(
                        {
                            "qualified_name": n,
                            "path": p,
                            "start_line": line,
                            "end_line": line + 5,
                            "tier": "overlay",
                            "symbol_id": f"id:{n}",
                            "via": "added",
                        }
                        for p, n, line in self.added
                    ),
                ],
                "touched_source_left_out": self.left_out,
                "by_hop_counts": {1: sum(n for *_, n in self.touched)},
                "verdict": "",
                "epistemic": "exact",
                "causes": [],
                "paths_seen": [
                    {"path": p, "class": "test" if is_test_path(p) else "src"}
                    for p in body["files"]
                ],
            }
        if op == "code.coverage_claim":
            return {"verdict": "covered_by", "strongest_tier": "executed", "tests": []}
        if op == "code.symbol_history":
            return {"verdict": "history", "summary": {}, "regression_prs": []}
        if op == "code.test_home":
            return {"verdict": "none"}
        if op == "code.test_gate":
            return {"tests": [], "tests_total": 0, "changed_files": body["files"]}
        raise AssertionError(op)


async def _no_tracker(
    org: str, ns: str, pr: int, syms: list[dict[str, Any]]
) -> tuple[str, list[dict[str, Any]]]:
    return rb.NOT_BOUND, []


def _added_files(paths: tuple[str, ...]) -> str:
    """A diff that adds each of `paths` whole, twenty lines each."""
    return "".join(
        f"diff --git a/{p} b/{p}\nnew file mode 100644\n--- /dev/null\n+++ b/{p}\n"
        "@@ -0,0 +1,20 @@\n" + "+x\n" * 20
        for p in paths
    )


def _inputs(
    paths: tuple[str, ...] = (LEDGER, MAILER, ROUTES),
    diff: str | None = None,
    *,
    open: bool = False,
) -> rb.BriefInputs:
    return rb.BriefInputs(
        open=open,
        org=ORG,
        ns=NS,
        pr_number=12,
        merge_sha=SHA,
        title="Ledger entries carry their currency",
        changed_paths=list(paths),
        diff=_diff(paths) if diff is None else diff,
        diff_unread=False,
        parent_sha=PARENT,
        indexed_commit=SHA,
    )


def _wire_touched(rows: list[dict[str, Any]]) -> tuple[list[tuple[str, str, int, int]], int]:
    """Impact's touched list for `rows`, as the (path, name, line, callers) the fakes read."""
    from server.code.app.symbol import impact

    wire, left_out = impact._touched_wire(rows)
    return [(r["path"], r["qualified_name"], r["start_line"], 0) for r in wire], left_out


def _rows(paths: list[str], per_file: int) -> list[dict[str, Any]]:
    return [
        {
            "symbol_id": f"{p}.f{i}",
            "qualified_name": f"{p}.f{i}",
            "path": p,
            "start_line": i,
            "tier": "treesitter",
            "via": "hunk",
        }
        for p in paths
        for i in range(per_file)
    ]


TESTS = [f"tests/test_job_{i:02}.py" for i in range(60)]


def test_round_robin_by_file_takes_one_item_per_file_before_a_second() -> None:
    items = [("a", 1), ("a", 2), ("a", 3), ("b", 1), ("c", 1), ("c", 2)]
    assert round_robin_by_file(items, lambda i: i[0]) == [
        ("a", 1),
        ("b", 1),
        ("c", 1),
        ("a", 2),
        ("c", 2),
        ("a", 3),
    ]
    assert round_robin_by_file([], lambda i: i) == []


@pytest.mark.asyncio
async def test_a_brief_that_reads_every_definition_claims_one_per_file_first() -> None:
    """Five touched definitions in two files, all read: the rows and the claims take one
    per file before a second, as on a brief that leaves some unread."""
    touched = TOUCHED[60:]
    calls = _Calls(touched)
    payload = await review_brief_build.build_brief(
        _inputs((MAILER, ROUTES)), call=calls, repo=_Repo(touched), tracker_rows=_no_tracker
    )
    sym = payload["sections"]["symbols"]
    assert rb.SYMBOLS_NOT_READ not in payload and "not_read" not in sym
    rows = [r["qualified_name"] for r in sym["rows"]]
    assert rows[:2] == ["web.routes.checkout", "notify.mailer.render"]
    claimed = [b["symbol"] for op, b in calls.calls if op == "code.coverage_claim"]
    assert claimed == rows


@pytest.mark.asyncio
async def test_a_wide_pr_reads_every_changed_file_and_names_the_definitions_it_left_out() -> None:
    """Sixty-five touched definitions in three files, sixty of them in the file that sorts
    first: every file holds a read row, each file's most-called first; the claims,
    records and tracker read start with one definition per file; the definitions left out
    are named by file, and the note counts them. The caller counts and the function rows
    of the files read are one read each."""
    repo, calls = _Repo(), _Calls()
    tracked: list[list[str]] = []

    async def tracker(
        org: str, ns: str, pr: int, syms: list[dict[str, Any]]
    ) -> tuple[str, list[dict[str, Any]]]:
        tracked.append([s["qualified_name"] for s in syms])
        return rb.NOT_BOUND, []

    payload = await review_brief_build.build_brief(
        _inputs(), call=calls, repo=repo, tracker_rows=tracker
    )
    sym = payload["sections"]["symbols"]
    assert len(sym["rows"]) == rb.MAX_SYMBOL_ROWS
    # stored one per file before a second, so a budget trims a second row first
    assert [r["qualified_name"] for r in sym["rows"][:3]] == [
        "billing.ledger.Ledger.entry_59",
        "web.routes.checkout",
        "notify.mailer.render",
    ]
    by_path: dict[str, list[str]] = {}
    for r in sym["rows"]:
        by_path.setdefault(r["path"], []).append(r["qualified_name"])
    assert set(by_path) == {LEDGER, MAILER, ROUTES}
    assert sorted(by_path[MAILER]) == ["notify.mailer.render", "notify.mailer.send"]
    assert len(by_path[ROUTES]) == 3
    # the ledger's most-called methods are the ones read
    assert sorted(by_path[LEDGER]) == [f"billing.ledger.Ledger.entry_{i:02}" for i in range(15, 60)]
    left = [[f"billing.ledger.Ledger.entry_{i:02}", 10 * i + 1] for i in range(15)]
    assert payload[rb.SYMBOLS_NOT_READ] == [
        {"path": LEDGER, "definitions_left_out": 15, "definitions": left}
    ]
    assert sym["causes"][0] == "not_read:15"
    assert sym["note"].startswith("50 of 65 touched definitions read in 3 of 3 files;")
    claimed = [b["symbol"] for op, b in calls.calls if op == "code.coverage_claim"]
    assert claimed[:3] == [r["qualified_name"] for r in sym["rows"][:3]]
    history = [b["name"] for op, b in calls.calls if op == "code.symbol_history"]
    assert {h.split(":", 1)[0] for h in history} == {LEDGER, MAILER, ROUTES}
    # the tracker is asked about the rows read, in their order
    assert tracked == [[r["qualified_name"] for r in sym["rows"]]]
    [read] = repo.function_reads
    assert read["paths"] == [LEDGER, ROUTES, MAILER]
    [counted] = repo.caller_reads
    assert len(counted) == len(TOUCHED)
    # every touched definition is counted; only the rows read show fan-in
    assert repo.stats_reads == [[f"id:{r['qualified_name']}" for r in sym["rows"]]]
    # the partial read keeps the verdict open
    assert rb.brief_verdict(payload["sections"])[1][0] == "symbols:not_read:15"


@pytest.mark.asyncio
async def test_the_unread_list_is_stored_beside_the_sections_and_served_in_symbols() -> None:
    """The stored symbols section holds no `not_read`: a build that budgets only a
    section's rows, and reads only `sections`, never serves the list. `serve` puts it in
    the served symbols section, under the budget."""
    payload = await review_brief_build.build_brief(
        _inputs(), call=_Calls(), repo=_Repo(), tracker_rows=_no_tracker
    )
    sym = payload["sections"]["symbols"]
    assert "not_read" not in sym
    served, _, _ = rb.serve(payload, tier="trivial", requested=[])
    assert served["symbols"]["not_read"] == payload[rb.SYMBOLS_NOT_READ]
    budget = rb.estimate_tokens(sym["rows"])
    served, used, _ = rb.serve(payload, tier="trivial", requested=["symbols"], budget=budget)
    out = served["symbols"]
    assert len(out["rows"]) < len(sym["rows"]) and used <= budget
    assert out["not_read"] and not any("definitions" in g for g in out["not_read"])


@pytest.mark.asyncio
async def test_every_touched_file_is_ranked_by_its_callers_however_many_files_change() -> None:
    """Seventy files of one touched definition each, the first twenty never called and
    the later files called most: every definition has its callers counted, so the rows
    are the fifty called files, ten of them past the sixtieth; the function rows are read
    for those files alone, and the uncalled ones are named in `not_read`."""
    touched = [
        (f"svc/mod_{i:02}.py", f"svc.m{70 - i:02}.run", 1, i if i >= 20 else 0) for i in range(70)
    ]
    callers = {p: n for p, _, _, n in touched}
    paths = tuple(p for p, *_ in touched)
    repo = _Repo(touched)
    payload = await review_brief_build.build_brief(
        _inputs(paths), call=_Calls(touched), repo=repo, tracker_rows=_no_tracker
    )
    [counted] = repo.caller_reads
    assert {d.removeprefix("id:") for d in counted} == {n for p, n, *_ in touched}
    sym = payload["sections"]["symbols"]
    assert len(sym["rows"]) == rb.MAX_SYMBOL_ROWS
    assert {r["path"] for r in sym["rows"]} == set(paths[20:])
    assert all(r["callers_hop1"] == callers[r["path"]] for r in sym["rows"])
    [read] = repo.function_reads
    assert read["paths"] == [r["path"] for r in sym["rows"]]
    assert [g["path"] for g in payload[rb.SYMBOLS_NOT_READ]] == list(paths[:20])
    assert sym["causes"][0] == "not_read:20"
    assert sym["note"].startswith("50 of 70 touched definitions read in 50 of 70 files;")


@pytest.mark.asyncio
async def test_files_no_row_names_lead_not_read_and_stay_named_under_a_budget() -> None:
    """Sixty-six files: the first sixty hold a called `run` and an uncalled `helper`, the
    first ten never called, and six later ones one uncalled definition each. Fifty files
    get a row; the sixteen with no call lead `not_read`. A budget that trims thirty rows
    turns each into one more in its file's count, so all sixty-six files stay named."""
    touched = [
        row
        for i in range(60)
        for row in (
            (f"svc/mod_{i:02}.py", f"svc.mod_{i:02}.run", 1, i if i >= 10 else 0),
            (f"svc/mod_{i:02}.py", f"svc.mod_{i:02}.helper", 20, 0),
        )
    ] + [(f"svc/late_{i}.py", f"svc.late_{i}.run", 1, 0) for i in range(6)]
    paths = tuple(dict.fromkeys(p for p, *_ in touched))
    payload = await review_brief_build.build_brief(
        _inputs(paths), call=_Calls(touched), repo=_Repo(touched), tracker_rows=_no_tracker
    )
    sym = payload["sections"]["symbols"]
    read = {r["path"] for r in sym["rows"]}
    assert read == set(paths[10:60])
    unread = [*paths[:10], *paths[60:]]
    groups = [g["path"] for g in payload[rb.SYMBOLS_NOT_READ]]
    assert groups == [*unread, *paths[10:60]]
    trimmed = {r["path"] for r in sym["rows"][20:]}
    counts = [
        {
            "path": g["path"],
            "definitions_left_out": g["definitions_left_out"] + (g["path"] in trimmed),
        }
        for g in payload[rb.SYMBOLS_NOT_READ]
    ]
    budget = rb.estimate_tokens(sym["rows"][:20]) + rb.estimate_tokens(counts)
    served, _, _ = rb.serve(payload, tier="full", requested=["symbols"], budget=budget)
    assert served["symbols"]["not_read"] == counts
    assert served["symbols"]["rows"] == sym["rows"][:20]


@pytest.mark.asyncio
async def test_an_open_prs_added_files_are_read_however_many_files_it_changes() -> None:
    """An open PR changes sixty files the index holds and adds five: the files it adds
    hold only functions the PR adds, listed after every index row, and they are ranked
    with the rest (no index row, no callers), so a tie on no callers can read them; the
    function rows are read for the index's files read alone."""
    touched = [
        (f"svc/mod_{i:02}.py", f"svc.mod_{i:02}.run", 1, 5 if i < 45 else 0) for i in range(60)
    ]
    added = [(f"app/new_{i}.py", f"app.new_{i}.handle", 1) for i in range(5)]
    paths = tuple(p for p, *_ in touched)
    new = tuple(p for p, *_ in added)
    repo = _Repo(touched)
    payload = await review_brief_build.build_brief(
        _inputs((*paths, *new), _diff(paths) + _added_files(new), open=True),
        call=_Calls(touched, added=tuple(added)),
        repo=repo,
        tracker_rows=_no_tracker,
    )
    [read] = repo.function_reads
    assert read["paths"] == list(paths[:45])
    sym = payload["sections"]["symbols"]
    assert {r["path"] for r in sym["rows"]} == {*paths[:45], *new}
    assert [g["path"] for g in payload[rb.SYMBOLS_NOT_READ]] == list(paths[45:])


@pytest.mark.asyncio
async def test_not_read_keeps_impacts_order_when_an_open_pr_adds_files() -> None:
    """An open PR changes seventy files the index holds, the first fifty called, and adds
    five: the fifty called files are read, and `not_read` lists the rest in impact's
    order, every index file before the added ones."""
    files = 70
    touched = [
        (f"svc/mod_{i:02}.py", f"svc.mod_{i:02}.run", 1, 5 if i < rb.MAX_SYMBOL_ROWS else 0)
        for i in range(files)
    ]
    added = [(f"app/new_{i}.py", f"app.new_{i}.handle", 1) for i in range(5)]
    paths = tuple(p for p, *_ in touched)
    new = tuple(p for p, *_ in added)
    payload = await review_brief_build.build_brief(
        _inputs((*paths, *new), _diff(paths) + _added_files(new), open=True),
        call=_Calls(touched, added=tuple(added)),
        repo=_Repo(touched),
        tracker_rows=_no_tracker,
    )
    sym = payload["sections"]["symbols"]
    assert {r["path"] for r in sym["rows"]} == set(paths[: rb.MAX_SYMBOL_ROWS])
    assert [g["path"] for g in payload[rb.SYMBOLS_NOT_READ]] == [*paths[rb.MAX_SYMBOL_ROWS :], *new]


@pytest.mark.asyncio
async def test_each_files_most_called_definition_is_read_however_many_the_file_holds() -> None:
    """Forty files of ten touched definitions each, each file's busiest last: every touched
    definition has its callers counted, in one read, so each file's row is its busiest."""
    touched = [
        (f"jobs/task_{f:02}.py", f"jobs.task_{f:02}.step_{i}", 10 * i + 1, i)
        for f in range(40)
        for i in range(10)
    ]
    repo = _Repo(touched)
    payload = await review_brief_build.build_brief(
        _inputs(tuple(dict.fromkeys(p for p, *_ in touched))),
        call=_Calls(touched),
        repo=repo,
        tracker_rows=_no_tracker,
    )
    [counted] = repo.caller_reads
    assert len(counted) == len(touched)
    rows = payload["sections"]["symbols"]["rows"]
    assert [r["qualified_name"] for r in rows[:40]] == [
        f"jobs.task_{f:02}.step_9" for f in range(40)
    ]


@pytest.mark.asyncio
async def test_a_files_row_at_the_cap_is_its_logic_not_the_wiring_it_adds() -> None:
    """Fifty new C++ files, each adding a registration with one call site and a `run`
    with none: the section may fold a registration, so at the cap every file's row is its
    `run` and the registrations are named in `not_read`."""
    touched = [
        row
        for i in range(rb.MAX_SYMBOL_ROWS)
        for row in (
            (f"plugins/p{i:02}.cpp", f"app::registerPluginP{i:02}", 1, 1),
            (f"plugins/p{i:02}.cpp", f"app::PluginP{i:02}::run", 10, 0),
        )
    ]
    paths = tuple(dict.fromkeys(p for p, *_ in touched))
    payload = await review_brief_build.build_brief(
        _inputs(paths, _added_files(paths)),
        call=_Calls(touched),
        repo=_Repo(touched),
        tracker_rows=_no_tracker,
    )
    sym = payload["sections"]["symbols"]
    assert [r["qualified_name"] for r in sym["rows"]] == [
        f"app::PluginP{i:02}::run" for i in range(rb.MAX_SYMBOL_ROWS)
    ]
    assert [g["definitions"][0][0] for g in payload[rb.SYMBOLS_NOT_READ]] == [
        f"app::registerPluginP{i:02}" for i in range(rb.MAX_SYMBOL_ROWS)
    ]


@pytest.mark.asyncio
async def test_a_constructor_or_one_line_definition_the_pr_changes_keeps_its_files_slot() -> None:
    """Fifty files, one row each: a changed constructor with the most callers and a
    changed one-line override are not wiring the PR adds, so nothing may fold them and
    each keeps its file's row over a less-called definition."""
    init, total = "billing.ledger.Ledger.__init__", "billing.ledger.Ledger.total"
    supports, render = "web.routes.Handler.supports_x", "web.routes.Handler.render"
    touched = [
        (LEDGER, init, 10, 120),
        (LEDGER, total, 60, 2),
        (ROUTES, supports, 5, 4),
        (ROUTES, render, 20, 1),
        *((f"svc/mod_{i:02}.py", f"svc.mod_{i:02}.run", 1, 0) for i in range(48)),
    ]
    payload = await review_brief_build.build_brief(
        _inputs(tuple(dict.fromkeys(p for p, *_ in touched))),
        call=_Calls(touched, lines={init: 40, supports: 1}),
        repo=_Repo(touched, lines={init: 40, supports: 1}),
        tracker_rows=_no_tracker,
    )
    sym = payload["sections"]["symbols"]
    read = {r["path"]: r["qualified_name"] for r in sym["rows"]}
    assert (read[LEDGER], read[ROUTES]) == (init, supports)
    assert payload[rb.SYMBOLS_NOT_READ] == [
        {"path": LEDGER, "definitions_left_out": 1, "definitions": [[total, 60]]},
        {"path": ROUTES, "definitions_left_out": 1, "definitions": [[render, 20]]},
    ]


@pytest.mark.asyncio
async def test_the_function_rows_of_every_file_read_are_one_statement() -> None:
    """The brief reads the function rows of the files of its `MAX_SYMBOL_ROWS` rows
    through the store in one statement."""
    from server.code.store.index.symbols import SymbolsMixin

    class _CH:
        def __init__(self) -> None:
            self.paths: list[list[str]] = []

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            self.paths.append(params["paths"])
            return []

    ch = _CH()
    paths = [f"svc/mod_{i:02}.py" for i in range(rb.MAX_SYMBOL_ROWS)]
    await review_brief_build._function_rows(_inputs(), SymbolsMixin(ch), paths, [])
    assert ch.paths == [paths]


@pytest.mark.asyncio
async def test_caller_counts_reads_every_id_the_brief_can_send() -> None:
    """The brief sends at most two tier ids for each of twice impact's touched rows;
    `caller_counts` reads that many in one statement and no more."""
    from server.code.app.symbol import impact
    from server.code.store.index.edges import EdgesMixin

    class _CH:
        def __init__(self) -> None:
            self.ids: list[list[str]] = []

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            self.ids.append(params["ids"])
            return []

    ch = _CH()
    sent = 2 * 2 * impact.TOUCHED_ROWS
    await EdgesMixin(ch).caller_counts(ORG, NS, {f"id{i}": f"d{i}" for i in range(sent + 1)})
    assert len(ch.ids[0]) == sent


def test_impacts_touched_list_keeps_every_file_and_counts_what_it_leaves_out() -> None:
    """Past 200 index rows, impact keeps one per file before a second, in their order, and
    counts the rest; the functions the PR adds follow, 200 of them."""
    from server.code.app.symbol import impact

    indexed = [
        {
            "symbol_id": f"m{f}.f{i}",
            "qualified_name": f"m{f}.f{i}",
            "path": f"m{f}.py",
            "start_line": i,
            "tier": "scip",
            "via": "hunk",
        }
        for f in range(120)
        for i in range(3 if f < 10 else 2 if f < 110 else 25)
    ]
    added = [
        {
            "symbol_id": f"a{i}",
            "qualified_name": f"a{i}",
            "path": "new.py",
            "start_line": i,
            "tier": "overlay",
            "via": "added",
        }
        for i in range(205)
    ]
    wire, left_out = impact._touched_wire(indexed + added)
    index_rows = [r for r in wire if r["via"] != "added"]
    assert len(index_rows) == impact.TOUCHED_ROWS
    assert {r["path"] for r in index_rows} == {f"m{f}.py" for f in range(120)}
    kept = [r["qualified_name"] for r in index_rows]
    assert kept == [r["qualified_name"] for r in indexed if r["qualified_name"] in set(kept)]
    assert len(wire) - len(index_rows) == impact.TOUCHED_ROWS
    assert left_out == len(indexed) - impact.TOUCHED_ROWS + len(added) - impact.TOUCHED_ROWS


@pytest.mark.asyncio
async def test_definitions_impacts_list_left_out_count_as_not_read() -> None:
    """Impact's `touched_source_left_out` joins the definitions the brief did not read: named
    nowhere, they are counted in the cause and the note."""
    payload = await review_brief_build.build_brief(
        _inputs(), call=_Calls(left_out=150), repo=_Repo(), tracker_rows=_no_tracker
    )
    sym = payload["sections"]["symbols"]
    assert sum(len(g["definitions"]) for g in payload[rb.SYMBOLS_NOT_READ]) == 15
    assert sym["causes"][0] == "not_read:165"
    # impact's list may leave whole files out, so the note gives no file total
    assert sym["note"].startswith("50 of 215 touched definitions read in 3 files;")


def test_the_cut_note_counts_the_folds_with_the_definitions_and_one_file_alone() -> None:
    note = review_brief_build._symbols_note(
        read=50, total=51, read_files=1, all_files=1, kept=47, folded=3
    )
    assert note == "50 of 51 touched definitions read (3 collapsed) in 1 of 1 file"
    note = review_brief_build._symbols_note(
        read=50, total=52, read_files=1, all_files=2, kept=50, folded=0
    )
    assert note == "50 of 52 touched definitions read in 1 of 2 files"


def test_a_budget_thins_the_names_left_out_then_counts_each_row_it_trims() -> None:
    """Under a token budget the symbols section drops its `not_read` groups' names and
    keeps one count per file, then trims its rows from the end, each into its file's
    count, and drops the counts last, the last group first: every changed file stays named
    until the counts go."""
    cart = "web/cart.py"
    rows = [
        {"qualified_name": f"f{i}", "path": p, "start_line": i, "callers_hop1": 0}
        for i, p in enumerate([LEDGER, MAILER, ROUTES, cart, LEDGER])
    ]
    names = [[f"g{i}", i] for i in range(40)]
    not_read = [
        {"path": p, "definitions_left_out": 40, "definitions": names} for p in (LEDGER, MAILER)
    ]
    sym = {**rb.section(rb.SERVED, verdict="touched", rows=rows), "not_read": not_read}
    served, _ = rb.apply_budget({"symbols": sym}, ["symbols"], 0)
    assert served["symbols"]["not_read"] == not_read and served["symbols"]["rows"] == rows

    def counts(*left: tuple[str, int]) -> list[dict[str, Any]]:
        return [{"path": p, "definitions_left_out": n} for p, n in left]

    for kept, left in (
        # the last file's names go first; its count stays
        (5, [not_read[0], *counts((MAILER, 40))]),
        (5, counts((LEDGER, 40), (MAILER, 40))),
        # a file's second row goes first, into its own count
        (4, counts((LEDGER, 41), (MAILER, 40))),
        # a file that loses its only row gets a count, in the rows' order
        (2, counts((LEDGER, 41), (MAILER, 40), (ROUTES, 1), (cart, 1))),
        (1, counts((LEDGER, 41), (MAILER, 41), (ROUTES, 1), (cart, 1))),
    ):
        budget = rb.estimate_tokens(rows[:kept]) + rb.estimate_tokens(left)
        served, used = rb.apply_budget({"symbols": sym}, ["symbols"], budget)
        out = served["symbols"]
        assert out["rows"] == rows[:kept] and out["not_read"] == left
        assert out["truncated"] is True and used == out["tokens"] <= budget
    # past the rows, the last row's file is the first count to go
    left = counts((LEDGER, 42), (MAILER, 41), (ROUTES, 1))
    served, _ = rb.apply_budget({"symbols": sym}, ["symbols"], rb.estimate_tokens(left))
    assert served["symbols"]["rows"] == [] and served["symbols"]["not_read"] == left
    served, _ = rb.apply_budget({"symbols": sym}, ["symbols"], 1)
    assert served["symbols"]["rows"] == [] and "not_read" not in served["symbols"]
    # the stored section is left as it was
    assert sym["not_read"] == not_read and len(sym["rows"]) == len(rows)


def test_impacts_touched_list_puts_source_rows_before_tests_and_counts_only_them() -> None:
    """Test rows never take a source row's place, and the ones past the cap are not
    counted: a test is never a brief's subject."""
    touched, left_out = _wire_touched(_rows(TESTS, 5) + _rows([LEDGER, MAILER], 3))
    assert [p for p, *_ in touched[:6]] == [LEDGER] * 3 + [MAILER] * 3
    assert len(touched) == 200 and left_out == 0
    # within the cap the list is impact's own order
    paths = [LEDGER, TESTS[0], MAILER]
    assert [p for p, *_ in _wire_touched(_rows(paths, 1))[0]] == paths


@pytest.mark.asyncio
async def test_a_test_only_pr_with_a_wide_touched_list_has_no_source_change() -> None:
    """A rename across sixty test modules touches 300 index rows: impact lists 200 and
    counts none left out, so the brief reads nothing and answers `no_source_change`."""
    touched, left_out = _wire_touched(_rows(TESTS, 5))
    payload = await review_brief_build.build_brief(
        _inputs(tuple(TESTS)),
        call=_Calls(touched=touched, left_out=left_out),
        repo=_Repo(touched=touched),
        tracker_rows=_no_tracker,
    )
    sym = payload["sections"]["symbols"]
    assert not any(c.startswith("not_read") for c in sym["causes"])
    assert rb.SYMBOLS_NOT_READ not in payload
    assert rb.brief_verdict(payload["sections"])[0] == "no_source_change"


@pytest.mark.asyncio
async def test_each_overload_shows_its_own_fan_in() -> None:
    """Two overloads share a (path, name) key; each row's fan-in is read under the id its
    callers are counted under, and the name's busiest count reaches both."""
    path, name = "plugins/codec.cpp", "app::encode"
    pairs = [
        (review_brief_build._symbol_row(w), w)
        for w in (
            {"qualified_name": name, "path": path, "start_line": 3, "symbol_id": "s-int"},
            {
                "qualified_name": name,
                "path": path,
                "start_line": 9,
                "symbol_id": "s-str",
                "tier_ids": ["s-str", "t"],
            },
        )
    ]
    stats = {
        "s-int": {"fan_in_calls": 4, "fan_in_nontest": 3, "fan_in_name": 40},
        "s-str": {"fan_in_calls": 40, "fan_in_nontest": 30, "fan_in_name": 40},
    }

    class _Stats:
        async def symbol_stats(self, org: str, ns: str, ids: list[str]) -> dict[str, Any]:
            return {i: stats[i] for i in ids if i in stats}

    overload_ids = {(path, name): ["s-int", "s-str", "t"]}
    await review_brief_build._read_fan_in(pairs, _inputs(), _Stats(), overload_ids, [])
    (a, _), (b, _) = pairs
    assert (a["fan_in"], a["fan_in_nontest"], a["fan_in_name"]) == (4, 3, 40)
    assert (b["fan_in"], b["fan_in_nontest"], b["fan_in_name"]) == (40, 30, 40)


def test_a_row_only_the_compiler_holds_ranks_as_a_row_that_cannot_fold() -> None:
    """A new file adds a registration, a function only the compiler tier holds and a
    one-line override both tiers name by one id: impact spans the compiler-only function's
    first line alone, an extent `_collapse` does not know, so it never folds and leads its
    file over the two rows that may, however called the override is."""
    path = "plugins/codec.cpp"
    pairs = [
        (review_brief_build._symbol_row(w) | {"callers_hop1": n}, w)
        for w, n in (
            (
                {
                    "qualified_name": "app::registerCodec",
                    "path": path,
                    "start_line": 1,
                    "end_line": 3,
                    "tier": "treesitter",
                    "symbol_id": "t-reg",
                },
                1,
            ),
            (
                {
                    "qualified_name": "app::Codec::encode",
                    "path": path,
                    "start_line": 8,
                    "end_line": 8,
                    "tier": "scip",
                    "symbol_id": "s-enc",
                },
                0,
            ),
            (
                {
                    "qualified_name": "app::Codec::getName",
                    "path": path,
                    "start_line": 12,
                    "end_line": 12,
                    "tier": "scip",
                    "symbol_id": "s-name",
                    "tier_ids": ["s-name"],
                },
                2,
            ),
        )
    ]
    read, unread = review_brief_build._pick(pairs, {path: [(1, 20)]})
    assert [r["qualified_name"] for r, _ in read] == [
        "app::Codec::encode",
        "app::Codec::getName",
        "app::registerCodec",
    ]
    assert unread == []
