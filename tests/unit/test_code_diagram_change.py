"""code.diagram kind=change (`server/code/app/diagram/change.py`, `diagram.change_graph`):
where a change's diff comes from and which cache keeps the diagram, the touched symbols
drawn first with one hop of callers and callees, the call sites the change touched drawn
thick, and the lines no symbol holds listed in `unplaced` within their caps."""

from __future__ import annotations

import ast
import asyncio
import contextvars
import inspect
import re
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_diagram import CodeDiagramInput, CodeDiagramOutput
from server.code.api.models_symbol import CodeEdgeWire
from server.code.app import commit_cache as cc
from server.code.app.commit_cache import CommitCache
from server.code.app.diagram import change as ch
from server.code.app.diagram import handler as h
from server.code.app.index import mirrors, pr_overlay
from server.code.app.index.review_brief import MAX_DIFF_CHARS, reversed_diff
from server.code.app.index.review_brief_build import MergedDiff
from server.code.app.symbol.diff import Side, _parse_unified_diff_full, unplaced_runs
from server.code.app.symbol.impact import DiffTouch
from server.code.domain import diagram as dg
from server.code.domain import lines_since
from server.code.domain.diagram import (
    CHANGE_TOUCHED_MAX,
    REPLY_CAUSES,
    UNPLACED_MAX,
    UNPLACED_MAX_CHARS,
    Site,
    Symbol,
    change_graph,
    changed_call_site,
    unplaced_sites,
)
from server.code.domain.extract.extractor_stamp import stage_stamps
from server.code.domain.mermaid import check_flowchart
from server.code.domain.units import reply_chars
from server.core.errors import NotFoundError, ValidationError
from server.core.ttl_cache import TtlCache
from server.observability import degradations
from server.settings import settings
from tests.unit.test_code_diagram_handler import SHA, _Repo

ROOT = Path(__file__).resolve().parents[2]
MERGE, PARENT, HEAD, BASE = "c" * 40, "d" * 40, "e" * 40, "f" * 40
CFG = SimpleNamespace(path_prefixes=("src/",), git_branch="main")


def _file_diff(path: str, header: str, *lines: str) -> str:
    body = "".join(f"{ln}\n" for ln in lines)
    return f"diff --git a/{path} b/{path}\n--- a/{path}\n+++ b/{path}\n{header}\n{body}"


# parent..merge: the merge adds a call to g on src/a.py:11
FORWARD = _file_diff("src/a.py", "@@ -10,1 +10,2 @@", " def f():", "+    g()")
# an open PR's base..head: the same call to g on src/a.py:11
OPEN_DIFF = FORWARD


def _row(sid: str, path: str, line: int, end: int = 0) -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "qualified_name": f"pkg.mod::{sid}",
        "name": sid,
        "path": path,
        "start_line": line,
        "end_line": end or line + 5,
        "tier": "scip",
        "kind": "function",
    }


def _edge(src: str, dst: str, path: str, line: int, tier: str = "scip") -> CodeEdgeWire:
    return CodeEdgeWire(
        edge_kind="calls",
        from_symbol=f"pkg.mod::{src}",
        to_symbol=f"pkg.mod::{dst}",
        from_symbol_id=src,
        to_symbol_id=dst,
        path=path,
        line=line,
        tier=tier,
        confidence=0.95,
    )


class _ChangeRepo(_Repo):
    """The handler test's fake index with the coverage reads a change diagram makes."""

    def __init__(self) -> None:
        super().__init__()
        self.live: set[str] | None = None  # None: every path is held

    async def scip_covered_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths)

    async def live_paths_present(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths) if self.live is None else set(paths) & self.live


def _overlay(
    head: str = HEAD, base: str = BASE, *, ok: bool = True, reason: str = "", diff: str = OPEN_DIFF
) -> Any:
    return SimpleNamespace(
        ok=ok, reason=reason, head_sha=head, base_sha=base, diff=diff, symbols=[]
    )


@pytest.fixture
def env(monkeypatch):
    """A fake index and mirror, fresh caches, and the reads a change diagram makes,
    recorded: where its diff came from, what `diff_touch` was given, and the walks."""
    repo = _ChangeRepo()
    e: dict[str, Any] = {
        "repo": repo,
        "traces": [],
        "merged": {},  # pr -> facts
        "tips": {},  # pr -> PrTips
        "overlays": {},  # pr -> overlay
        "merged_diff": MergedDiff(PARENT, FORWARD, "", SHA, (), {}, ""),
        "rows": {"src/a.py": [_row("f", "src/a.py", 10)]},  # path -> the rows it touches
        "touch_causes": [],
        "unmapped": {},
        "walks": {
            "callers": [_edge("main", "f", "src/main.py", 4)],
            "callees": [_edge("f", "g", "src/a.py", 11)],
        },
        "on_touch": None,
        "actor": "alice",
        "cfg": CFG,  # the namespace's repository entry
        "reads": [],
        "touches": [],
        "walked": [],
    }

    async def merged_pr_facts(repo_, org, ns, cfg, *, pr_number):
        e["reads"].append(("facts", pr_number))
        return e["merged"].get(pr_number)

    async def open_pr_tips(cfg, pr_number):
        e["reads"].append(("tips", pr_number))
        return e["tips"].get(pr_number)

    async def load_overlay(repo_, org, ns, pr_number):
        e["reads"].append(("overlay", pr_number))
        return e["overlays"].get(pr_number) or _overlay(ok=False, reason="head_not_in_mirror")

    async def history_dir(cfg, **kw):
        e["reads"].append(("history_dir", kw.get("clone", True)))
        return "/mirror", ""

    async def merged_diff(repo_, org, ns, **kw):
        e["reads"].append(("merged_diff", kw["merge_sha"], kw["rows_at"]))
        return e["merged_diff"]

    async def diff_touch(
        repo_, org, ns, *, files, diff, overlay, new_side_sha="", exclude_paths=()
    ):
        e["touches"].append(
            {"diff": diff, "overlay": overlay, "sha": new_side_sha, "exclude": set(exclude_paths)}
        )
        if e["on_touch"] is not None:
            e["on_touch"]()
        _, _, changes = _parse_unified_diff_full(diff)
        changes = {p: hs for p, hs in changes.items() if p not in exclude_paths}
        rows = [r for p in changes for r in e["rows"].get(p, [])]
        ids = [str(r["symbol_id"]) for r in rows]
        causes = list(e["touch_causes"])
        # a pull request's new side is read for every changed file
        read = frozenset(changes if overlay is not None or new_side_sha else ())
        return DiffTouch(
            list(changes), rows, rows, ids, (rows, rows), causes, e["unmapped"], changes, read
        )

    async def walk_edges(
        repo_, org, ns, input, *, direction, seed_ids, via_for, overlay, via_member
    ):
        e["walked"].append((direction, list(seed_ids), input, overlay))
        return list(e["walks"][direction]), False, 1, {}, []

    async def declined(repo_, org, ns, seeds):
        return 0, 0

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(h, "CodeRepo", lambda: repo)
    monkeypatch.setattr(cc, "CodeRepo", lambda: repo)
    l1 = TtlCache(900, name="code.commit.diagram", maxsize=256)
    monkeypatch.setattr(h, "DIAGRAM_CACHE", CommitCache("diagram", version=1, l1=l1))
    private = TtlCache(300, name="code.diagram_diff", maxsize=128)
    monkeypatch.setattr(h, "DIFF_CACHE", private)
    monkeypatch.setattr(h, "schedule_code_trace", lambda **k: e["traces"].append(k))
    monkeypatch.setattr(h, "label_actor", lambda: e["actor"])
    monkeypatch.setattr(h, "repo_for_namespace", lambda org, ns: e["cfg"])
    monkeypatch.setattr(ch, "repo_for_namespace", lambda org, ns: e["cfg"])
    monkeypatch.setattr(ch, "merged_pr_facts", merged_pr_facts)
    monkeypatch.setattr(ch, "open_pr_tips", open_pr_tips)
    monkeypatch.setattr(ch, "_pr_overlay", load_overlay)
    monkeypatch.setattr(ch, "history_dir", history_dir)
    monkeypatch.setattr(ch, "merged_diff", merged_diff)
    monkeypatch.setattr(ch, "diff_touch", diff_touch)
    monkeypatch.setattr(ch, "_walk_edges", walk_edges)
    monkeypatch.setattr(ch, "_declined_safe", declined)
    return e


def _call(**body: Any) -> CodeDiagramOutput:
    inp = CodeDiagramInput(org="acme", namespace="repo", kind="change", **body)

    async def main() -> CodeDiagramOutput:
        degradations.begin()
        return await h.handle_code_diagram(inp)

    return contextvars.copy_context().run(asyncio.run, main())


def _reads(env: dict[str, Any], what: str) -> list[Any]:
    return [r for r in env["reads"] if r[0] == what]


# ---- refusals -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({}, "change needs pr_number or diff"),
        ({"diff": " \n"}, "change needs pr_number or diff"),
        ({"pr_number": 7, "diff": FORWARD}, "change takes pr_number or diff, not both"),
    ],
)
def test_a_change_request_without_exactly_one_source_is_refused(env, body, message):
    with pytest.raises(ValidationError, match=message):
        _call(**body)
    assert env["reads"] == [] and env["repo"].calls == []


def test_a_pr_of_a_namespace_with_no_repository_entry_is_not_found(env, monkeypatch):
    monkeypatch.setattr(ch, "repo_for_namespace", lambda org, ns: None)
    with pytest.raises(NotFoundError, match="PR #7: namespace 'repo' has no repository entry"):
        _call(pr_number=7)


def test_a_pr_neither_merged_nor_open_in_the_mirror_is_not_found(env):
    with pytest.raises(NotFoundError) as e:
        _call(pr_number=9)
    assert str(e.value) == "no open or merged PR #9 in this index (head_not_in_mirror)"
    assert env["touches"] == []


# ---- a merged PR ----------------------------------------------------------------------


def test_a_merged_pr_is_drawn_from_its_diff_reversed_onto_the_merge_and_kept_by_commit(env):
    env["merged"][7] = {"pr_number": 7, "merge_sha": MERGE, "files": ["src/a.py"]}
    first = _call(pr_number=7)
    # the old side is the merge the index holds, the new side its parent
    (touch,) = env["touches"]
    assert touch["diff"] == reversed_diff(FORWARD) and touch["sha"] == PARENT
    assert touch["overlay"] is None and touch["exclude"] == set()
    assert _reads(env, "history_dir") == [("history_dir", False)], "no clone starts"
    assert _reads(env, "merged_diff") == [("merged_diff", MERGE, SHA)]
    assert _reads(env, "tips") == [], "a merged PR is no open one"
    assert first.summary.startswith(f"Change diagram of PR #7 (merged as {MERGE[:7]}): ")
    assert "1 at a changed call site, drawn thick" in first.summary
    assert re.search(r"n\d+ ==> n\d+", first.mermaid) and check_flowchart(first.mermaid) == []
    assert env["repo"].inserts == ["diagram"]
    second = _call(pr_number=7)
    assert second.cached and second.mermaid == first.mermaid
    assert len(env["touches"]) == 1 and len(env["walked"]) == 2, "a hit does no graph work"


def test_a_merged_pr_whose_diff_the_mirror_cannot_give_is_not_found(env):
    env["merged"][7] = {"pr_number": 7, "merge_sha": MERGE, "files": ["src/a.py"]}
    gap = "no_git_mirror: acme/x not on this host yet"
    env["merged_diff"] = MergedDiff("", "", gap, SHA, (), {}, gap)
    with pytest.raises(
        NotFoundError, match=re.escape(f"the merge's diff could not be read ({gap})")
    ):
        _call(pr_number=7)
    assert env["touches"] == []


def test_a_file_changed_since_the_merge_is_placed_on_the_head_or_listed_unplaced(env):
    """A drifted file whose lines the hunks since the merge place is read where its lines
    are now; one they cannot place is left out of the touch, so its lines land on no other
    code, and listed in `unplaced` at the first line the merge changed."""
    b_diff = _file_diff("src/b.py", "@@ -20,1 +20,2 @@", " def h():", "+    k()")
    c_diff = _file_diff("src/c.py", "@@ -30,1 +30,2 @@", " def m():", "+    n()")
    since = {"src/b.py": [lines_since.Hunk(1, 0, 1, 2)]}
    files = ["src/a.py", "src/b.py", "src/c.py", "README.md"]
    env["merged"][7] = {"pr_number": 7, "merge_sha": MERGE, "files": files}
    drifted = ("src/b.py", "src/c.py", "README.md")
    env["merged_diff"] = MergedDiff(PARENT, FORWARD + b_diff + c_diff, "", SHA, drifted, since, "")
    out = _call(pr_number=7)
    (touch,) = env["touches"]
    assert touch["exclude"] == {"src/c.py"}, "a file that defines nothing is no cause"
    assert "+++ b/src/b.py\n@@ -22,2 +20,1 @@" in touch["diff"], "moved by the two lines above"
    assert out.unplaced == ["src/c.py:31"]
    assert "drifted_since_merge" in out.causes and out.epistemic == "lower_bound"
    assert "; 1 file changed since the merge." in out.summary
    assert "unplaced run" not in out.summary, "a drifted file is no run outside a symbol"


@pytest.mark.parametrize(("line", "thick"), [(23, True), (21, False)])
def test_a_merged_prs_call_site_is_thick_on_the_line_it_has_on_the_head(env, line, thick):
    """src/b.py gained two lines above the merge's call to k since the merge: the call is
    drawn thick at its line on the head, and plain at the line it had at the merge."""
    b_diff = _file_diff("src/b.py", "@@ -20,1 +20,2 @@", " def h():", "+    k()")
    since = {"src/b.py": [lines_since.Hunk(1, 0, 1, 2)]}
    env["merged"][7] = {"pr_number": 7, "merge_sha": MERGE, "files": ["src/b.py"]}
    env["merged_diff"] = MergedDiff(PARENT, b_diff, "", SHA, ("src/b.py",), since, "")
    env["rows"] = {"src/b.py": [_row("h", "src/b.py", 22)]}
    env["walks"] = {"callers": [], "callees": [_edge("h", "k", "src/b.py", line)]}
    out = _call(pr_number=7)
    assert out.edges == 1 and ("==>" in out.mermaid) is thick


# src/big.py's second hunk changes line 5003; its old range also holds lines 5000-5001,
# a function it leaves alone
_BIG_SECOND = "@@ -5000,7 +5000,7 @@\n"
_BIG_REST = _file_diff("src/c.py", "@@ -30,1 +30,2 @@", " def m():", "+    n()")
_BIG_REST += _file_diff("README.md", "@@ -1,1 +1,1 @@", "-a", "+b")


def _long_diff(before: str) -> str:
    """`before`, then src/big.py's change: a first hunk whose context fills the diff up to
    a second hunk, whose header ends one character under MAX_DIFF_CHARS and whose lines go
    past it; then src/c.py's change and a README's. A diff reversed keeps its layout."""
    big = _file_diff("src/big.py", "@@ -1,2 +1,2 @@", "-x = 1", "+x = 2")
    filler = "#" * (MAX_DIFF_CHARS - 1 - len(before) - len(big) - 2 - len(_BIG_SECOND))
    big += f" {filler}\n{_BIG_SECOND} a\n b\n c\n-d = 1\n+d = 2\n e\n f\n g\n"
    diff = before + big + _BIG_REST
    assert diff.index(_BIG_SECOND) + len(_BIG_SECOND) == MAX_DIFF_CHARS - 1
    return diff


@pytest.mark.parametrize("merged", [True, False])
def test_a_diff_past_the_cap_is_cut_at_a_file_and_the_files_left_out_are_counted(env, merged):
    """Cut inside src/big.py's second hunk, the diff would read that hunk's header without
    its lines as changing its whole old range, and mark big's function touched: the diff
    is read up to the file before, and the source files after are counted, the README
    aside."""
    if merged:
        env["merged"][7] = {"pr_number": 7, "merge_sha": MERGE, "files": ["src/a.py"]}
        env["merged_diff"] = MergedDiff(PARENT, _long_diff(FORWARD), "", SHA, (), {}, "")
    else:
        env["overlays"][7] = _overlay(diff=_long_diff(OPEN_DIFF))
    env["rows"] |= {
        "src/big.py": [_row("far", "src/big.py", 5000, 5001)],
        "src/c.py": [_row("m", "src/c.py", 30)],
    }
    out = _call(pr_number=7)
    (touch,) = env["touches"]
    sent = reversed_diff(FORWARD) if merged else OPEN_DIFF
    assert touch["diff"] == sent.removesuffix("\n")
    assert [n.symbol_id for n in out.node_index if n.touched] == ["f"]
    assert "diff_cut" in out.causes and out.epistemic == "lower_bound"
    assert "; 2 files cut from the diff." in out.summary
    assert not out.truncated and out.omitted_nodes == 0, "nothing drawn was cut"


def test_a_first_file_past_the_cap_keeps_the_hunks_that_fit_whole():
    """No file boundary under the cap: the diff is cut before the hunk that crosses it."""
    diff = _long_diff("")
    kept, cut = ch._cut(diff, ("src/",))
    (first, second) = _parse_unified_diff_full(diff)[2]["src/big.py"]
    assert _parse_unified_diff_full(kept)[2] == {"src/big.py": [first]}
    assert second.removed == ((5003, 5003),) and _BIG_SECOND not in kept
    assert cut == {"src/big.py", "src/c.py"}
    assert ch._cut(diff, ("lib/",))[1] == set(), "a file outside the index is no cut"
    assert ch._cut(_BIG_REST, ("src/",)) == (_BIG_REST, set())


def test_a_first_file_whose_first_hunk_crosses_the_cap_is_left_out_whole(env):
    """No hunk of the first file fits under the cap: its header alone would read as
    changing every function in it, so nothing is read and the source files are counted."""
    big = _file_diff(
        "src/big.py", "@@ -1,2 +1,2 @@", "-x = 1", "+x = 2", " " + "#" * MAX_DIFF_CHARS
    )
    env["overlays"][7] = _overlay(diff=big + _BIG_REST)
    env["rows"] |= {
        "src/big.py": [_row("far", "src/big.py", 1, 3)],
        "src/c.py": [_row("m", "src/c.py", 30)],
    }
    assert ch._cut(big + _BIG_REST, ("src/",)) == ("", {"src/big.py", "src/c.py"})
    out = _call(pr_number=7)
    assert [t["diff"] for t in env["touches"]] == [""]
    assert not [n for n in out.node_index if n.touched]
    assert "diff_cut" in out.causes and "; 2 files cut from the diff." in out.summary


class _Index:
    """The index reads the real `diff_touch` and `merged_diff` make: `rows` are its
    definitions, `head` its indexed commit."""

    def __init__(self, rows: list[dict[str, Any]], head: str = "") -> None:
        self.rows, self.head = rows, head
        self.asked: list[list[str]] = []

    async def functions_for_paths(self, org, ns, paths, **kw):
        self.asked.append(list(paths))
        return [dict(r) for r in self.rows if r["path"] in paths]

    async def all_state(self, org, ns):
        return {"extractor_stamp_symbol": {"value": stage_stamps()["symbol"]}}

    async def get_state(self, org, ns, key):
        return self.head if key == "git_head" else None


@pytest.fixture
def real_touch(monkeypatch):
    """The real `diff_touch` over an index whose prefixes are CFG's."""
    from server.code.app.symbol import impact

    monkeypatch.setattr(impact, "_indexed_prefixes", lambda org, ns: CFG.path_prefixes)
    impact._SYMBOL_STAGE_CACHE.clear()

    def touch(index: _Index, diff: str, **kw: Any) -> DiffTouch:
        return asyncio.run(impact.diff_touch(index, "acme", "touch", diff=diff, overlay=None, **kw))

    return touch


def test_diff_touch_reads_an_excluded_file_as_if_the_diff_did_not_name_it(real_touch):
    """The real `diff_touch`: a drifted file's lines would land on other code, so neither
    its hunks nor its rows are read; read again without the exclusion, they place."""
    index = _Index([_row("f", "src/b.py", 10, 20), _row("m", "src/c.py", 30, 40)])
    # removals alone: the old side is the index's, and no new side is read
    diff = _file_diff("src/b.py", "@@ -12,1 +11,0 @@", "-    a()")
    # src/c.py: a module-level line, then one inside `m`
    diff += _file_diff("src/c.py", "@@ -1,1 +0,0 @@", "-X = 1", "@@ -31,1 +29,0 @@", "-    n()")

    def touch(exclude: frozenset[str]) -> DiffTouch:
        return real_touch(index, diff, files=["src/c.py"], exclude_paths=exclude)

    out = touch(frozenset({"src/c.py"}))
    assert out.seed_paths == ["src/b.py"] and index.asked == [["src/b.py"]]
    assert list(out.changes) == ["src/b.py"] and out.unmapped == {}
    assert [r["symbol_id"] for r in out.touched_rows] == ["f"]
    assert all(r["path"] != "src/c.py" for r in [*out.symbol_rows, *out.touched_rows])
    whole = touch(frozenset())
    assert whole.seed_paths == ["src/c.py", "src/b.py"]
    assert {r["symbol_id"] for r in whole.touched_rows} == {"f", "m"}
    assert [a for a, _, _ in whole.unmapped["src/c.py"]] == [1]


# ---- an open PR -----------------------------------------------------------------------


def test_an_open_pr_is_keyed_by_its_head_and_base_and_a_hit_loads_no_overlay(env):
    env["tips"][8] = pr_overlay.PrTips(HEAD, BASE)
    env["overlays"][8] = _overlay()
    first = _call(pr_number=8)
    assert first.summary.startswith(f"Change diagram of PR #8 (open at {HEAD[:7]}): ")
    (touch,) = env["touches"]
    assert touch["diff"] == OPEN_DIFF and touch["overlay"] is env["overlays"][8]
    assert all(w[3] is env["overlays"][8] for w in env["walked"])
    assert len(_reads(env, "overlay")) == 1 and env["repo"].inserts == ["diagram"]
    second = _call(pr_number=8)
    assert second.cached and len(_reads(env, "overlay")) == 1, "a hit loads no overlay"
    assert _reads(env, "history_dir") == [], "nor reads the mirror's history"
    # a push moves the head: another key
    env["tips"][8] = pr_overlay.PrTips("1" * 40, BASE)
    env["overlays"][8] = _overlay("1" * 40)
    assert not _call(pr_number=8).cached and len(_reads(env, "overlay")) == 2


def test_an_open_pr_with_no_tips_is_named_by_its_overlay_loaded_once(env):
    """With no mirror ref to read the tips from (the mirror is not on this host), the
    overlay names the PR: it is loaded once, drawn from, and keys the diagram by the range
    it read, so a later call that reads the tips finds it."""
    env["overlays"][8] = _overlay()
    first = _call(pr_number=8)
    assert first.summary.startswith(f"Change diagram of PR #8 (open at {HEAD[:7]}): ")
    assert _reads(env, "overlay") == [("overlay", 8)]
    (touch,) = env["touches"]
    assert touch["diff"] == OPEN_DIFF and touch["overlay"] is env["overlays"][8]
    assert len(env["walked"]) == 2 and all(w[3] is env["overlays"][8] for w in env["walked"])
    assert env["repo"].inserts == ["diagram"]
    env["tips"][8] = pr_overlay.PrTips(HEAD, BASE)
    assert _call(pr_number=8).cached and _reads(env, "overlay") == [("overlay", 8)]


def test_an_open_pr_whose_head_moved_before_its_overlay_loaded_is_served_and_not_kept(env):
    env["tips"][8] = pr_overlay.PrTips(HEAD, BASE)
    env["overlays"][8] = _overlay("1" * 40)
    out = _call(pr_number=8)
    assert out.nodes and out.summary.startswith("Change diagram of PR #8 (open at 1111111)")
    assert env["repo"].inserts == [] and not _call(pr_number=8).cached


def test_an_open_pr_whose_overlay_is_off_by_the_time_it_loads_is_not_found(env):
    env["tips"][8] = pr_overlay.PrTips(HEAD, BASE)
    env["overlays"][8] = _overlay(ok=False, reason="no_merge_base")
    with pytest.raises(
        NotFoundError, match=r"no open or merged PR #8 in this index \(no_merge_base\)"
    ):
        _call(pr_number=8)


def test_a_pr_named_while_a_read_degraded_is_drawn_and_not_kept(env, monkeypatch):
    """A mirror lookup that fails names a merged PR as an open one: the diagram is served,
    and neither cache keeps it under the range the lookup named."""

    async def unread(repo_, org, ns, cfg, *, pr_number):
        degradations.partial("git_mirror", "brief_missing", "git log timed out")
        return None

    monkeypatch.setattr(ch, "merged_pr_facts", unread)
    env["tips"][8] = pr_overlay.PrTips(HEAD, BASE)
    env["overlays"][8] = _overlay()
    assert _call(pr_number=8).nodes
    assert env["repo"].inserts == [] and len(h.DIFF_CACHE) == 0
    assert not _call(pr_number=8).cached


# ---- a raw diff -----------------------------------------------------------------------


def test_a_raw_diff_is_kept_only_in_this_process_under_its_caller(env):
    first = _call(diff=OPEN_DIFF)
    assert first.summary.startswith("Change diagram of the diff: 1 touched symbol, 2 neighbours")
    assert env["repo"].inserts == [] and env["repo"].rows == {}
    assert len(h.DIAGRAM_CACHE._l1) == 0, "the shared cache holds no caller's diff"
    assert env["reads"] == [], "a diff names no PR to look for"
    assert _call(diff=OPEN_DIFF).cached
    env["actor"] = "bob"
    assert not _call(diff=OPEN_DIFF).cached
    assert len(env["touches"]) == 2
    # the trace row names the diff by its size, never its text
    trace = env["traces"][0]
    assert trace["query"] == "diff" and trace["route"] == "diagram_change"
    assert trace["args"] == {
        "kind": "change",
        "max_nodes": 60,
        "max_edges": 120,
        "diff_bytes": len(OPEN_DIFF),
        "cached": False,
    }
    assert "g()" not in repr(env["traces"])


def test_a_degraded_raw_diff_build_is_served_and_not_kept(env):
    env["on_touch"] = lambda: degradations.partial("clickhouse", "rows_unread", "x")
    assert _call(diff=OPEN_DIFF).nodes
    assert len(h.DIFF_CACHE) == 0 and not _call(diff=OPEN_DIFF).cached


@pytest.mark.parametrize("body", [{"pr_number": 7}, {"diff": OPEN_DIFF}])
def test_a_change_of_the_indexed_prefixes_is_a_cache_miss(env, body):
    """The repository entry's prefixes bound what a change reads (the source files the cut
    counts, a merged PR's files changed since the merge, the files `diff_touch` places), so
    after they change at the same head and graph stamp the diagram is drawn again."""
    env["merged"][7] = {"pr_number": 7, "merge_sha": MERGE, "files": ["src/a.py"]}
    assert not _call(**body).cached and _call(**body).cached
    env["cfg"] = SimpleNamespace(path_prefixes=("src/", "lib/"), git_branch="main")
    assert not _call(**body).cached and len(env["touches"]) == 2


def test_the_trace_row_of_a_pr_names_the_pr(env):
    env["merged"][7] = {"pr_number": 7, "merge_sha": MERGE, "files": ["src/a.py"]}
    _call(pr_number=7)
    (trace,) = env["traces"]
    assert trace["query"] == "pr 7" and trace["args"]["pr_number"] == 7


# ---- what is drawn --------------------------------------------------------------------


def _many(files: int, per_file: int) -> tuple[str, dict[str, list[dict[str, Any]]]]:
    """A diff changing `per_file` functions in each of `files` files, and their rows."""
    diff, rows = "", {}
    for i in range(files):
        path = f"src/m{i}.py"
        rows[path] = [_row(f"f{i}_{j}", path, 10 * j + 1, 10 * j + 9) for j in range(per_file)]
        for j in range(per_file):
            diff += _file_diff(path, f"@@ -{10 * j + 2},1 +{10 * j + 2},1 @@", "-a", "+b")
    return diff, rows


def test_every_touched_function_is_drawn_first_and_highlighted(env):
    diff, env["rows"] = _many(3, 3)
    del env["rows"]["src/m2.py"][1:]  # seven functions in three files
    env["walks"] = {
        "callers": [_edge("main", "f0_0", "src/main.py", 4)],
        "callees": [_edge("f1_1", "f2_0", "src/m1.py", 12)],
    }
    out = _call(diff=diff)
    touched = [n.symbol_id for n in out.node_index if n.touched]
    assert len(touched) == 7 and set(touched) == {
        r["symbol_id"] for rows in env["rows"].values() for r in rows
    }
    assert out.summary.startswith(
        "Change diagram of the diff: 7 touched symbols, 1 neighbour, 2 edges"
    )
    assert out.epistemic == "exact" and out.causes == []


def test_past_forty_touched_symbols_the_rest_are_not_walked_and_the_summary_names_where(env):
    diff, env["rows"] = _many(9, 5)  # 45 functions
    out = _call(diff=diff)
    (_, seeds, walk_input, _), _ = env["walked"]
    assert len(seeds) == CHANGE_TOUCHED_MAX
    assert walk_input.depth == 1 and walk_input.edge_kinds == ["calls"]
    assert walk_input.max_nodes == 240 and not walk_input.include_lessons
    assert sum(n.touched for n in out.node_index) == CHANGE_TOUCHED_MAX
    assert "touched_symbols_capped" in out.causes and out.truncated
    assert "; 40 of 45 touched symbols drawn." in out.summary
    assert out.summary.endswith(" To see the rest: pass a diff of fewer files.")
    assert out.node_index[-1].label == "5 more not shown"
    # a merged PR's touched symbols are listed by its review brief: code.impact reads an
    # open PR's range, which for a merged PR holds nothing or the PR again
    env["merged"][7] = {"pr_number": 7, "merge_sha": MERGE, "files": list(env["rows"])}
    env["merged_diff"] = MergedDiff(PARENT, diff, "", SHA, (), {}, "")
    merged = _call(pr_number=7)
    assert merged.summary.endswith(
        ' To see the rest: call code.review_brief pr_number=7 sections=["symbols"].'
    )
    env["tips"][8] = pr_overlay.PrTips(HEAD, BASE)
    env["overlays"][8] = _overlay(diff=diff)
    opened = _call(pr_number=8)
    assert opened.summary.endswith(
        " To see the rest: call code.impact pr_number=8 for every touched symbol."
    )


def test_a_touched_symbol_past_the_cap_that_a_walk_reaches_is_drawn_touched(env):
    """The 42nd of 45 touched symbols calls the first: drawn where its row is, as touched,
    and counted among the touched symbols drawn; only the four no walk reached fold."""
    diff, env["rows"] = _many(9, 5)  # 45 functions; f8_1 is the 42nd
    env["walks"] = {"callers": [_edge("f8_1", "f0_0", "src/m8.py", 12)], "callees": []}
    out = _call(diff=diff)
    (later,) = [n for n in out.node_index if n.symbol_id == "f8_1"]
    assert later.touched and (later.path, later.line) == ("src/m8.py", 11)
    assert sum(n.touched for n in out.node_index) == 41
    assert out.omitted_nodes == 4 and out.node_index[-1].label == "4 more not shown"
    assert "; 41 of 45 touched symbols drawn." in out.summary
    assert out.summary.startswith("Change diagram of the diff: 41 touched symbols, 0 neighbours")
    assert "touched_symbols_capped" in out.causes and out.truncated


def test_two_files_rows_of_one_touched_id_are_one_node_at_the_first(env):
    """An id names no file, so two files' rows of one name share it: one node, at the
    first row's place, which caps nothing."""
    env["rows"]["src/b.py"] = [_row("f", "src/b.py", 3)]
    out = _call(diff=OPEN_DIFF + _file_diff("src/b.py", "@@ -3,1 +3,2 @@", " def f():", "+  g()"))
    ((_, seeds, _, _), _) = env["walked"]
    assert seeds.count("f") == 1 and out.omitted_nodes == 0 and not out.truncated
    assert "touched_symbols_capped" not in out.causes and "drawn;" not in out.summary
    assert all("more not shown" not in n.label for n in out.node_index)
    (f,) = [n for n in out.node_index if n.touched]
    assert (f.path, f.line) == ("src/a.py", 10)


def test_lines_no_symbol_holds_are_listed_in_path_and_line_order(env):
    diff = _file_diff("src/b.py", "@@ -9,1 +9,1 @@", "-X = 1", "+X = 2")
    diff += _file_diff("src/b.py", "@@ -2,0 +3,2 @@", "+Y = 1", "+Z = 1")
    diff += _file_diff("src/a.py", "@@ -2,1 +2,1 @@", "-import os", "+import sys")
    env["unmapped"] = {
        "src/b.py": [(9, 9, "removed"), (9, 9, "added"), (3, 3, "added"), (4, 4, "added")],
        "src/a.py": [(2, 2, "removed"), (2, 2, "added")],
    }
    env["touch_causes"] = ["unmapped_changes"]
    out = _call(diff=diff)
    assert out.unplaced == ["src/a.py:2", "src/b.py:3", "src/b.py:9"]
    assert "unmapped_changes" in out.causes and out.epistemic == "lower_bound"
    assert "; 3 unplaced runs." in out.summary


def test_a_new_side_not_read_is_named_as_code_impact_names_it(env):
    env["touch_causes"] = ["new_side_unread"]
    out = _call(diff=OPEN_DIFF)
    assert out.causes == ["new_side_unread"] and out.epistemic == "lower_bound"


def test_a_changed_file_the_index_does_not_hold_is_counted(env):
    env["repo"].live = set()
    out = _call(diff=OPEN_DIFF + _file_diff("src/new.py", "@@ -0,0 +1,1 @@", "+x = 1"))
    assert "1 changed file not indexed" in out.summary
    assert "external_calls" in out.causes


def test_every_cause_a_change_diagram_names_is_a_reply_cause():
    """The diagram package's own causes and those `diff_touch` passes on."""
    from server.code.app.symbol import impact

    names = set(re.findall(r"\bCAUSE_[A-Z_]+\b", inspect.getsource(impact.diff_touch)))
    assert len(names) == 4, names
    for path in sorted((ROOT / "server/code/app/diagram").glob("*.py")):
        names |= set(re.findall(r"\bCAUSE_[A-Z_]+\b", path.read_text(encoding="utf-8")))
    for name in names:
        value = getattr(dg, name, None) or getattr(impact, name)
        assert value in REPLY_CAUSES, name


def test_the_post_image_tier_is_the_overlays():
    assert dg.POST_IMAGE_TIER == pr_overlay.OVERLAY_TIER


# ---- change_graph -----------------------------------------------------------------------


def test_a_call_site_is_changed_when_its_line_is_on_the_side_its_tier_reads():
    old = {"a.py": [(10, 12)]}
    new = {"a.py": [(40, 40)]}
    assert changed_call_site(Site("x", "y", "a.py", 11, 1.0, "scip"), old, new)
    assert not changed_call_site(Site("x", "y", "a.py", 13, 1.0, "treesitter"), old, new)
    assert not changed_call_site(Site("x", "y", "b.py", 11, 1.0, "scip"), old, new)
    # a post-image edge's line is the PR head's
    assert changed_call_site(Site("x", "y", "a.py", 40, 1.0, "overlay"), old, new)
    assert not changed_call_site(Site("x", "y", "a.py", 11, 1.0, "overlay"), old, new)


def test_an_open_prs_context_line_is_no_changed_call_site(env):
    """A post-image edge on a line the hunk only shows as context is drawn as any other."""
    env["tips"][8] = pr_overlay.PrTips(HEAD, BASE)
    env["overlays"][8] = _overlay()
    env["walks"] = {
        "callers": [],
        "callees": [
            _edge("f", "g", "src/a.py", 11, "overlay"),
            _edge("f", "k", "src/a.py", 10, "overlay"),
        ],
    }
    out = _call(pr_number=8)
    assert out.mermaid.count("==>") == 1 and out.mermaid.count("-->") == 1


def _graph(walked: int, neighbours: int, *, unwalked: int = 0, **kw: Any) -> dg.DiagramGraph:
    """`walked` touched symbols with `neighbours` callers, and `unwalked` more touched symbols
    past the cap that no walk reaches."""
    symbols = {f"t{i}": Symbol(f"m::t{i}", "src/t.py", i + 1) for i in range(walked)}
    symbols |= {f"n{i}": Symbol(f"m::n{i}", "src/n.py", i + 1) for i in range(neighbours)}
    sites = [
        Site(f"n{i}", f"t{i % walked}", "src/n.py", i + 1, 0.9, "scip") for i in range(neighbours)
    ]
    args: dict[str, Any] = {
        "symbols": symbols,
        "old_lines": {},
        "new_lines": {},
        "title": "Change diagram of the diff",
        "pr_number": 0,
        "merged": False,
        "max_nodes": 60,
        "max_edges": 120,
    } | kw
    return change_graph([f"t{i}" for i in range(walked + unwalked)], sites, **args)


def test_neighbours_joined_to_more_touched_symbols_are_kept_first():
    symbols = {k: Symbol(f"m::{k}", "src/x.py", i + 1) for i, k in enumerate("abcdq")}
    sites = [
        Site("q", "a", "src/x.py", 1, 0.9, "scip"),
        Site("d", "a", "src/x.py", 2, 0.9, "scip"),
        Site("d", "b", "src/x.py", 3, 0.9, "scip"),
    ]
    graph = change_graph(
        ["a", "b"],
        sites,
        symbols=symbols,
        old_lines={},
        new_lines={},
        title="t",
        pr_number=0,
        merged=False,
        max_nodes=5,
        max_edges=10,
    )
    assert [n.key for n in graph.nodes] == ["a", "b", "d", "q"]


def test_the_levers_name_the_input_bounds():
    fields = CodeDiagramInput.model_fields
    bounds = {
        name: [m.le for m in fields[name].metadata if hasattr(m, "le")]
        for name in ("max_nodes", "max_edges")
    }
    assert bounds == {"max_nodes": [dg.MAX_NODES_TOP], "max_edges": [dg.MAX_EDGES_TOP]}


def test_neighbours_past_max_nodes_fold_with_their_levers():
    graph = _graph(2, 70)
    assert len(graph.nodes) == 59 and graph.omitted_nodes == 13 and graph.truncated
    assert dg.summary_for(graph).endswith(
        "; 13 neighbours folded. To see the rest: raise max_nodes (up to 200) or pass a diff "
        "of fewer files."
    )
    capped = _graph(2, 30, max_edges=10)
    assert dg.summary_for(capped).endswith(
        "; 20 edges past the cap. To see the rest: raise max_edges (up to 400)."
    )


def _pairs(n: int, count: int) -> list[tuple[int, int]]:
    """The first `count` ordered pairs (i, j), i < j < n."""
    return [(i, j) for i in range(n) for j in range(i + 1, n)][:count]


def test_a_merged_prs_summary_names_every_count_and_the_review_brief_lever():
    """45 touched symbols, 25 neighbours folded at the default max_nodes and 4 unplaced
    runs: every count stays, and the levers that do not fit yield from the last."""
    graph = _graph(
        40,
        44,
        unwalked=5,
        pr_number=1234,
        merged=True,
        title=f"Change diagram of PR #1234 (merged as {MERGE[:7]})",
        old_lines={"src/n.py": [(1, 3)]},
        unplaced=[f"src/u.py:{i}" for i in range(1, 5)],
    )
    summary = dg.summary_for(graph)
    assert len(summary) <= dg.SUMMARY_MAX
    assert summary == (
        f"Change diagram of PR #1234 (merged as {MERGE[:7]}): 40 touched symbols, "
        "19 neighbours, 19 edges (3 at a changed call site, drawn thick); 40 of 45 touched "
        "symbols drawn; 4 unplaced runs; 25 neighbours folded. To see the rest: call "
        'code.review_brief pr_number=1234 sections=["symbols"].'
    )


def test_the_widest_change_summary_keeps_the_counts_only_it_carries():
    """Every cap hit at once, four-digit counts, a six-digit PR, and the reply-size fit:
    the line holds no wording of every clause, so the levers yield, then the clauses whose
    counts `unplaced`, `omitted_nodes`, `omitted_edges` and `truncated` also carry, each
    whole. The touched, cut, unplaced, drifted and unindexed counts stay."""
    touched = [f"t{i}" for i in range(40)]
    near = [f"n{i}" for i in range(159 + 9_999)]
    symbols = {k: Symbol(f"m::{k}", "src/t.py", i + 1) for i, k in enumerate(touched)}
    symbols |= {k: Symbol(f"m::{k}", "src/n.py", i + 1) for i, k in enumerate(near)}
    sites = [Site(n, touched[i % 40], "src/n.py", i + 1, 0.9, "scip") for i, n in enumerate(near)]
    sites += [Site(n, t, "src/n.py", 1, 0.9, "scip") for n in near[:159] for t in touched]
    sites += [Site(a, b, "src/t.py", 1, 0.9, "scip") for a in touched for b in touched if a != b]
    # among the drawn nodes, 10,399 pairs: 9,999 past max_edges
    sites += [Site(near[i], near[j], "src/n.py", 1, 0.9, "scip") for i, j in _pairs(159, 2_479)]
    graph = change_graph(
        [*touched, *(f"u{i}" for i in range(9_999 - 40))],
        sites,
        symbols=symbols,
        old_lines={"src/n.py": [(1, 10**6)]},
        new_lines={},
        title=f"Change diagram of PR #123456 (merged as {MERGE[:7]})",
        pr_number=123_456,
        merged=True,
        max_nodes=200,
        max_edges=400,
        walk_cap=500,
        unplaced=[f"src/u.py:{i}" for i in range(1, 10_000)],
        drifted=[f"src/d{i}.py:1" for i in range(9_999)],
        unindexed=9_999,
        cut_files=9_999,
    )
    assert graph.notes[5:] == [
        "unplaced lists the first 50",
        "9,999 neighbours folded",
        "9,999 edges past the cap",
        "walk truncated at 500 edges",
    ]
    fitted = dg.trim(graph, keep_nodes=150, keep_edges=300)
    summary = dg.summary_for(fitted)
    assert len(summary) <= dg.SUMMARY_MAX
    for count in (
        "40 of 9,999 touched symbols drawn",
        "9,999 files cut from the diff",
        "9,999 unplaced runs",
        "9,999 files changed since the merge",
        "9,999 changed files not indexed",
    ):
        assert f"; {count};" in summary or f"; {count}…" in summary, count
    assert summary.endswith("…") and "To see" not in summary
    clauses = summary.removesuffix("…").split("; ")[1:]
    assert clauses == graph.notes[: len(clauses)], "no clause is cut in part"


def test_unplaced_is_capped_by_count_and_by_reply_characters():
    many = [f"src/a.py:{i}" for i in range(1, 80)]
    assert unplaced_sites(many) == many[:UNPLACED_MAX]
    wide = [f"{'调' * 400}/{i}.py:{i}" for i in range(40)]
    kept = unplaced_sites(wide)
    assert kept == wide[: len(kept)] and 0 < len(kept) < 40
    assert reply_chars(kept) <= UNPLACED_MAX_CHARS
    graph = _graph(1, 0, unplaced=many)
    assert graph.unplaced == many[:UNPLACED_MAX]
    assert dg.summary_for(graph).endswith("; 79 unplaced runs; unplaced lists the first 50.")


def test_the_floor_reply_with_a_full_unplaced_list_is_far_under_the_cap():
    graph = _graph(1, 0, unplaced=[f"{'调' * 400}/{i}.py:{i}" for i in range(60)])
    out = h._output(dg.trim(graph, keep_nodes=0, keep_edges=0), as_of=SHA, comment="c" * 200)
    assert reply_chars(out.model_dump()) < 15_000


# ---- the mirror ------------------------------------------------------------------------


def _git(cwd: Path, *argv: str) -> str:
    env = {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "HOME": str(cwd)}
    env |= {
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "PATH": "/usr/bin:/bin",
    }
    return subprocess.run(
        ["git", *argv], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_an_open_prs_tips_are_its_head_and_the_merge_base_the_overlay_reads(tmp_path, monkeypatch):
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "a.py").write_text("x = 1\n")
    _git(tmp_path, "add", "a.py")
    _git(tmp_path, "commit", "-q", "-m", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    (tmp_path / "a.py").write_text("x = 2\n")
    _git(tmp_path, "commit", "-q", "-am", "pr")
    head = _git(tmp_path, "rev-parse", "HEAD")
    _git(tmp_path, "update-ref", "refs/pull/8/head", head)
    _git(tmp_path, "checkout", "-q", "main")
    (tmp_path / "b.py").write_text("y = 1\n")
    _git(tmp_path, "add", "b.py")
    _git(tmp_path, "commit", "-q", "-m", "main moves on")

    async def here(cfg, **kw):
        assert kw == {"clone": False}
        return str(tmp_path / ".git"), ""

    monkeypatch.setattr(mirrors, "history_dir", here)
    tips = asyncio.run(pr_overlay.open_pr_tips(CFG, 8))
    assert tips == pr_overlay.PrTips(head, base)
    assert asyncio.run(pr_overlay.open_pr_tips(CFG, 9)) is None

    async def absent(cfg, **kw):
        return "", "no_git_mirror: acme/x not on this host yet"

    monkeypatch.setattr(mirrors, "history_dir", absent)
    assert asyncio.run(pr_overlay.open_pr_tips(CFG, 8)) is None


def test_a_merged_prs_facts_are_the_ledgers_when_it_names_the_merge_else_the_mirrors(
    monkeypatch,
):
    from server.code.app import review_brief as rb

    mirrored: list[int] = []

    async def mirror_facts(repo, org, ns, cfg, *, pr_number, merge_sha):
        mirrored.append(pr_number)
        return {"pr_number": pr_number, "merge_sha": MERGE, "files": []}

    class Ledger:
        def __init__(self, row: dict[str, Any] | None) -> None:
            self.row = row

        async def pr_merge_facts(self, org, ns, *, pr_number, merge_sha):
            return self.row

    def facts(row: dict[str, Any] | None) -> Any:
        return asyncio.run(rb.merged_pr_facts(Ledger(row), "acme", "repo", CFG, pr_number=7))

    monkeypatch.setattr(rb, "_mirror_facts", mirror_facts)
    row = {"pr_number": 7, "merge_sha": MERGE, "files": ["src/a.py"]}
    assert facts(row) == row and mirrored == []
    assert facts(None)["merge_sha"] == MERGE and mirrored == [7]
    assert facts({**row, "merge_sha": ""})["files"] == [] and mirrored == [7, 7]


# a test file at the PR's parent, at its merge, which adds a line to test_two, and at the
# head, which adds two lines above both tests
_TESTS = "src/pkg/test_a.py"
_TESTS_PARENT = (
    "def test_one():\n    assert f() == 1\n    assert f() != 2\n"
    "def test_two():\n    assert g() == 0\n"
)
_TESTS_MERGE = _TESTS_PARENT.replace("test_two():\n", "test_two():\n    assert g() != 3\n")


def test_a_merged_prs_test_file_changed_since_the_merge_is_drawn_at_its_head_line(
    tmp_path, monkeypatch, real_touch
):
    """The merge's line 5, in test_two, is line 7 on the head, where test_one holds line 5:
    a test file's drift is read, as a source file's is, so the line is placed on the head
    and test_two, not test_one, is drawn touched. The review brief, which reads no test
    file as a subject, reads no test file's drift."""
    from server.code.app.index.review_brief_build import merged_diff, reversed_on_index

    commits = []
    _git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / _TESTS).parent.mkdir(parents=True)
    for text in (_TESTS_PARENT, _TESTS_MERGE, "import os\n\n" + _TESTS_MERGE):
        (tmp_path / _TESTS).write_text(text)
        _git(tmp_path, "add", _TESTS)
        _git(tmp_path, "commit", "-q", "-m", str(len(commits)))
        commits.append(_git(tmp_path, "rev-parse", "HEAD"))
    parent, merge, head = commits
    git_dir = str(tmp_path / ".git")

    async def history_dir(cfg, **kw):
        return git_dir, ""

    monkeypatch.setattr(ch, "history_dir", history_dir)
    index = _Index([_row("test_one", _TESTS, 3, 5), _row("test_two", _TESTS, 6, 8)], head)
    source = ch.ChangeSource(7, CFG, merge_sha=merge, files=(_TESTS,))
    diff, new_side, first, drift = asyncio.run(ch._merged(index, "acme", "touch", source, head))
    assert (new_side, first, drift) == (parent, {}, False)
    touch = real_touch(index, diff, files=[], new_side_sha=new_side)
    assert [r["symbol_id"] for r in touch.touched_rows] == ["test_two"]

    brief = asyncio.run(
        merged_diff(
            index,
            "acme",
            "touch",
            git_dir=git_dir,
            gap="",
            merge_sha=merge,
            parent_sha="",
            changed_paths=[_TESTS],
            path_prefixes=CFG.path_prefixes,
            rows_at=head,
        )
    )
    assert (brief.drifted, brief.since) == ((), {})
    unmoved, _ = reversed_on_index(brief.diff, brief.since)
    touched = real_touch(index, unmoved, files=[], new_side_sha=parent).touched_rows
    assert [r["symbol_id"] for r in touched] == ["test_one"], "the merge's numbering"


def test_a_change_that_touches_no_symbol_walks_nothing_and_lists_its_lines(env):
    env["rows"] = {}
    env["unmapped"] = {"src/a.py": [(11, 11, "added")]}
    env["touch_causes"] = ["unmapped_changes"]
    out = _call(diff=OPEN_DIFF)
    assert env["walked"] == [] and out.nodes == 0 and out.unplaced == ["src/a.py:11"]
    assert out.summary.startswith("Change diagram of the diff: 0 touched symbols, 0 neighbours")
    assert check_flowchart(out.mermaid) == []


# ---- unplaced runs --------------------------------------------------------------------

# A five-file order service at its indexed commit, and a diff of three of its files:
# `reserve` refuses a quantity of zero or less, `charge` takes a currency, which
# `place_order` passes on the line that calls it, and the payments client adds the
# module-level constant the order service imports.
_SHOP = {
    "shop/api/handlers.py": '''\
"""HTTP handlers for the order endpoints."""

from shop.orders.service import cancel_order, get_order, place_order


def handle_create_order(request):
    body = request.json()
    order = place_order(body["customer_id"], body["items"])
    return {"status": 201, "order_id": order["id"]}


def handle_get_order(request, order_id):
    order = get_order(order_id)
    if order is None:
        return {"status": 404}
    return {"status": 200, "order": order}


def handle_cancel_order(request, order_id):
    cancel_order(order_id)
    return {"status": 204}
''',
    "shop/inventory/stock.py": '''\
"""Stock levels and reservations."""

MAX_PER_ORDER = 10

_STOCK = {"apple": 50, "pear": 20}


def available(sku):
    return _STOCK.get(sku, 0)


def reserve(items):
    for item in items:
        if item["qty"] > MAX_PER_ORDER:
            raise ValueError(f"at most {MAX_PER_ORDER} of {item['sku']}")
        if available(item["sku"]) < item["qty"]:
            raise ValueError(f"out of stock: {item['sku']}")
    for item in items:
        _STOCK[item["sku"]] -= item["qty"]


def release(items):
    for item in items:
        _STOCK[item["sku"]] = available(item["sku"]) + item["qty"]
''',
    "shop/orders/repository.py": '''\
"""Order storage, kept in memory."""

_ORDERS = {}
_SEQUENCE = [0]


def next_order_id():
    _SEQUENCE[0] += 1
    return f"ord-{_SEQUENCE[0]}"


def save_order(order):
    _ORDERS[order["id"]] = dict(order)


def load_order(order_id):
    return _ORDERS.get(order_id)
''',
    "shop/orders/service.py": '''\
"""Order workflow: reserve stock, take payment, store the order."""

from shop.inventory.stock import release, reserve
from shop.orders.repository import load_order, next_order_id, save_order
from shop.payments.client import charge, refund

TAX_RATE = 0.2


def order_total(items):
    subtotal = sum(item["price"] * item["qty"] for item in items)
    return round(subtotal * (1 + TAX_RATE), 2)


def place_order(customer_id, items):
    reserve(items)
    total = order_total(items)
    payment_id = charge(customer_id, total)
    order = {
        "id": next_order_id(),
        "customer_id": customer_id,
        "items": items,
        "total": total,
        "payment_id": payment_id,
    }
    save_order(order)
    return order


def get_order(order_id):
    return load_order(order_id)


def cancel_order(order_id):
    order = load_order(order_id)
    refund(order["payment_id"])
    release(order["items"])
    order["status"] = "cancelled"
    save_order(order)
''',
    "shop/payments/client.py": '''\
"""Client for the payment provider's HTTP API."""

import json
import urllib.request

PAYMENT_URL = "https://payments.example.invalid/v1"
TIMEOUT_S = 5


def _post(path, body):
    data = json.dumps(body).encode()
    req = urllib.request.Request(PAYMENT_URL + path, data=data, method="POST")
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
        return json.load(resp)


def charge(customer_id, amount):
    reply = _post("/charges", {"customer": customer_id, "amount": amount})
    return reply["id"]


def refund(payment_id):
    _post("/refunds", {"charge": payment_id})
''',
}
_SHOP_DIFF = (
    _file_diff(
        "shop/inventory/stock.py",
        "@@ -11,7 +11,7 @@ def available(sku):",
        " ",
        " def reserve(items):",
        "     for item in items:",
        '-        if item["qty"] > MAX_PER_ORDER:',
        '+        if item["qty"] <= 0 or item["qty"] > MAX_PER_ORDER:',
        "             raise ValueError(f\"at most {MAX_PER_ORDER} of {item['sku']}\")",
        '         if available(item["sku"]) < item["qty"]:',
        "             raise ValueError(f\"out of stock: {item['sku']}\")",
    )
    + _file_diff(
        "shop/orders/service.py",
        "@@ -2,7 +2,7 @@",
        " ",
        " from shop.inventory.stock import release, reserve",
        " from shop.orders.repository import load_order, next_order_id, save_order",
        "-from shop.payments.client import charge, refund",
        "+from shop.payments.client import DEFAULT_CURRENCY, charge, refund",
        " ",
        " TAX_RATE = 0.2",
        " ",
        "@@ -15,7 +15,7 @@ def order_total(items):",
        " def place_order(customer_id, items):",
        "     reserve(items)",
        "     total = order_total(items)",
        "-    payment_id = charge(customer_id, total)",
        "+    payment_id = charge(customer_id, total, currency=DEFAULT_CURRENCY)",
        "     order = {",
        '         "id": next_order_id(),',
        '         "customer_id": customer_id,',
    )
    + _file_diff(
        "shop/payments/client.py",
        "@@ -5,6 +5,7 @@ import urllib.request",
        " ",
        ' PAYMENT_URL = "https://payments.example.invalid/v1"',
        " TIMEOUT_S = 5",
        '+DEFAULT_CURRENCY = "EUR"',
        " ",
        " ",
        " def _post(path, body):",
        "@@ -14,8 +15,9 @@ def _post(path, body):",
        "         return json.load(resp)",
        " ",
        " ",
        "-def charge(customer_id, amount):",
        '-    reply = _post("/charges", {"customer": customer_id, "amount": amount})',
        "+def charge(customer_id, amount, currency):",
        '+    body = {"customer": customer_id, "amount": amount, "currency": currency}',
        '+    reply = _post("/charges", body)',
        '     return reply["id"]',
        " ",
        " ",
    )
)


def _rows_of(source: str, path: str) -> list[dict[str, Any]]:
    """The definition rows of a Python module, at the lines its parser gives them."""
    out: list[dict[str, Any]] = []

    def walk(body: list[ast.stmt], kind: str) -> None:
        for d in body:
            if isinstance(d, ast.ClassDef):
                out.append({**_row(d.name, path, d.lineno, d.end_lineno or 0), "kind": "class"})
                walk(d.body, "method")
            elif isinstance(d, ast.FunctionDef):
                out.append({**_row(d.name, path, d.lineno, d.end_lineno or 0), "kind": kind})
            elif isinstance(d, ast.If):  # a definition under it is the body's own
                walk(d.body + d.orelse, kind)

    walk(ast.parse(source).body, "function")
    return out


def _shop_rows() -> list[dict[str, Any]]:
    return [r for path, source in _SHOP.items() for r in _rows_of(source, path)]


@pytest.fixture
def real_change(env, monkeypatch):
    """`env` with the real `diff_touch` over an `_Index` of the rows given."""
    from server.code.app.symbol import impact

    monkeypatch.setattr(impact, "_indexed_prefixes", lambda org, ns: ())
    impact._SYMBOL_STAGE_CACHE.clear()

    def use(rows: list[dict[str, Any]]) -> None:
        async def touch(repo_, org, ns, **kw):
            return await impact.diff_touch(_Index(rows), org, ns, **kw)

        monkeypatch.setattr(ch, "diff_touch", touch)

    return use


def test_a_raw_diffs_lines_in_the_functions_it_touches_are_not_unplaced(env, real_change):
    """A raw diff reads no new side: the lines it adds inside `reserve`, `place_order` and
    `charge` are placed where the old side holds them, in the functions drawn touched, so
    only the two module-level runs are unplaced, the rewritten import at its line on the
    indexed commit and the added constant at its line in the diff's result."""
    real_change(_shop_rows())
    env["walks"] = {
        "callers": [_edge("place_order", "reserve", "shop/orders/service.py", 16)],
        "callees": [_edge("place_order", "charge", "shop/orders/service.py", 18)],
    }
    out = _call(diff=_SHOP_DIFF)
    touched = [(n.path, n.line) for n in out.node_index if n.touched]
    assert touched == [
        ("shop/inventory/stock.py", 12),
        ("shop/orders/service.py", 15),
        ("shop/payments/client.py", 17),
    ]
    assert out.unplaced == ["shop/orders/service.py:5", "shop/payments/client.py:8"]
    assert out.summary == (
        "Change diagram of the diff: 3 touched symbols, 0 neighbours, 2 edges "
        "(1 at a changed call site, drawn thick); 2 unplaced runs."
    )


def test_an_open_prs_file_with_no_new_side_is_held_by_the_old_side(env, real_change):
    """The real `diff_touch` over an open PR whose overlay parsed `src/a.py` and not
    `src/b.py` (a file past the 50 read, too large, or past the parse window): the line
    added in `f` is placed on its head, the one added in `g` is held where the indexed
    commit holds it, and only `src/b.py`'s module-level run is listed."""
    real_change([_row("f", "src/a.py", 1, 2), _row("g", "src/b.py", 4, 5)])
    diff = _file_diff("src/a.py", "@@ -1,1 +1,2 @@", " def f():", "+    y = 1")
    diff += _file_diff(
        "src/b.py", "@@ -1,1 +1,2 @@", " import os", "+import re", "@@ -4,1 +5,2 @@", " def g():"
    )
    diff += "+    y = 1\n"
    head_f = pr_overlay.OverlaySymbol(
        "f", "pkg.mod::f", "f", "function", "()", "src/a.py", 1, 3, "modified"
    )
    env["tips"][8] = pr_overlay.PrTips(HEAD, BASE)
    env["overlays"][8] = pr_overlay.PrOverlay(
        8, head_sha=HEAD, base_sha=BASE, diff=diff, symbols=[head_f], parsed=["src/a.py"]
    )
    env["walks"] = {"callers": [], "callees": []}
    out = _call(pr_number=8)
    touched = [(n.path, n.line) for n in out.node_index if n.touched]
    assert touched == [("src/a.py", 1), ("src/b.py", 4)]
    assert out.unplaced == ["src/b.py:2"]


_MODULE = "import os\n\nX = 1\n\n\nclass C:\n    a = 1\n\n    def m(self):\n        return 1\n"
_MODULE += "\n\ndef f():\n    x = 1\n    return x\n"
_TWO = "def a():\n    return 1\n\n\ndef b():\n    return 2\n"
_METHODS = "class C:\n    def a(self):\n        return 1\n\n    def b(self):\n        return 2\n"
_LOOP = "def f():\n    for x in y:\n        g(x)\n"
_ABOVE = "X = 1\ndef f():\n    return X\n"
_BELOW = "def a():\n    return 1\nX = 1\n"
_LOOP_METHOD = "class C:\n    def f(self):\n        for x in y:\n            g(x)\n"
_LOOP_METHODS = (
    _LOOP_METHOD.replace("f(self)", "a(self)") + "\n    def b(self):\n        return 2\n"
)
# a method defined under an `if` of the class body, which the extractor emits as a member
_GUARDED = "class C:\n    if FAST:\n        def a(self):\n            return 1\n\n"
_GUARDED += (
    "    def b(self):\n        w = []\n        x = 1\n        for v in w:\n            g(v)\n"
)


@pytest.mark.parametrize(
    ("source", "hunk", "unplaced"),
    [
        # a rewritten import: one run, at its line on the indexed commit
        (_MODULE, ("@@ -1,1 +1,1 @@", "-import os", "+import sys"), ["src/a.py:1"]),
        # three adjacent module-level lines: one run, at its first line
        (_MODULE, ("@@ -3,1 +3,4 @@", " X = 1", "+Y = 2", "+Z = 3", "+W = 4"), ["src/a.py:4"]),
        # a class body between its members: the class is not touched
        (_MODULE, ("@@ -7,1 +7,2 @@", "     a = 1", "+    b = 2"), ["src/a.py:8"]),
        # a run that only adds lines and starts with a statement at column 0 is a new
        # top-level statement, at its first new line: a new function after `f`'s last
        # line, and a decorator above `f`
        (_MODULE, ("@@ -15,1 +15,4 @@", "     return x", "+", "+", "+def g():"), ["src/a.py:16"]),
        (_MODULE, ("@@ -12,1 +12,2 @@", " ", "+@cache"), ["src/a.py:13"]),
        # a run that replaces lines from a module-level line into `f`, which it touches, is
        # listed: only a definition holding its first old line holds it
        (
            _ABOVE,
            ("@@ -1,2 +1,2 @@", "-X = 1", "-def f():", "+X = 2", "+def f(y):"),
            ["src/a.py:1"],
        ),
        # held by `f`: a run that replaces lines from its first old line in `f`, a rewritten
        # `def` line included, whatever the run adds; a run that only adds lines after a
        # line of `f` when its first line that is not blank is indented, whatever follows
        (_MODULE, ("@@ -14,1 +14,2 @@", "     x = 1", "+    y = x"), []),
        (_MODULE, ("@@ -13,1 +13,1 @@", "-def f():", "+def f(y):"), []),
        (_MODULE, ("@@ -15,1 +15,2 @@", "     return x", "+    print(x)"), []),
        (_MODULE, ("@@ -14,1 +14,4 @@", "     x = 1", '+    q = """', "+SELECT 1", '+"""'), []),
        (
            _MODULE,
            ("@@ -15,1 +15,3 @@", "-    return x", '+    return q("""', "+SELECT 1", '+""")'),
            [],
        ),
        (
            _MODULE,
            ("@@ -15,1 +15,4 @@", "-    return x", "+    return x + 1", "+", "+", "+def g():"),
            [],
        ),
        (
            _MODULE,
            ("@@ -15,1 +15,5 @@", "     return x", "+    print(x)", "+", "+", "+def g():"),
            [],
        ),
        # in a header-only hunk: inside `f`, and at the top of the file
        (_MODULE, ("@@ -14,0 +15,1 @@",), []),
        (_MODULE, ("@@ -0,0 +1,2 @@",), ["src/a.py:1"]),
        # a run from one touched definition into the next, over the blank lines between
        # them: from method `m` into `f`, from `a` into `b`, and between two methods of a
        # class it does not touch
        (
            _MODULE,
            ("@@ -10,4 +10,1 @@", "-        return 1", "-", "-", "-def f():", "+        return 2"),
            [],
        ),
        (
            _TWO,
            (
                "@@ -1,6 +1,2 @@",
                " def a():",
                "-    return 1",
                "-",
                "-",
                "-def b():",
                "-    return 2",
                "+    return 3",
            ),
            [],
        ),
        (
            _METHODS,
            (
                "@@ -2,5 +2,2 @@",
                "     def a(self):",
                "-        return 1",
                "-",
                "-    def b(self):",
                "-        return 2",
                "+        return 3",
            ),
            [],
        ),
        # an indented statement appended after a touched function's last line: at the end
        # of the file, of a method that ends the class, of one between two methods, of one
        # whose `def` line the hunk does not show, and of a method under an `if`
        (
            _LOOP,
            (
                "@@ -1,3 +1,4 @@",
                " def f():",
                "-    for x in y:",
                "+    for x in z:",
                "         g(x)",
                "+    return 1",
            ),
            [],
        ),
        (
            _LOOP_METHOD,
            (
                "@@ -1,4 +1,5 @@",
                " class C:",
                "     def f(self):",
                "-        for x in y:",
                "+        for x in z:",
                "             g(x)",
                "+        return 1",
            ),
            [],
        ),
        (
            _LOOP_METHODS,
            (
                "@@ -2,3 +2,4 @@",
                "     def a(self):",
                "-        for x in y:",
                "+        for x in z:",
                "             g(x)",
                "+        return 1",
            ),
            [],
        ),
        (
            _LOOP_METHOD,
            (
                "@@ -3,2 +3,3 @@",
                "-        for x in y:",
                "+        for x in z:",
                "             g(x)",
                "+        return 1",
            ),
            [],
        ),
        (
            _GUARDED,
            (
                "@@ -2,3 +2,3 @@",
                "     if FAST:",
                "         def a(self):",
                "-            return 1",
                "+            return 2",
                "@@ -8,3 +8,4 @@",
                "         x = 1",
                "-        for v in w:",
                "+        for v in z:",
                "             g(v)",
                "+        return 1",
            ),
            [],
        ),
        # a column-0 comment is read past: the statement below it decides
        (
            _LOOP,
            (
                "@@ -1,3 +1,5 @@",
                " def f():",
                "-    for x in y:",
                "+    for x in z:",
                "         g(x)",
                "+# g(x + 1)",
                "+    return 1",
            ),
            [],
        ),
        # after blank lines below a touched function's last line: an indented line is the
        # function's, a column-0 one is a new statement
        (
            _TWO,
            ("@@ -1,3 +1,4 @@", " def a():", "-    return 1", "+    return 3", " ", "+    x = 2"),
            [],
        ),
        (
            _TWO,
            ("@@ -1,3 +1,4 @@", " def a():", "-    return 1", "+    return 3", " ", "+x = 2"),
            ["src/a.py:4"],
        ),
        # an indented line added after a module-level line below a touched function is
        # listed: the line it follows is in no touched definition
        (
            _BELOW,
            (
                "@@ -1,3 +1,4 @@",
                " def a():",
                "-    return 1",
                "+    return 2",
                " X = 1",
                "+    y = 2",
            ),
            ["src/a.py:4"],
        ),
    ],
)
def test_a_raw_diffs_run_is_unplaced_once_unless_a_touched_function_holds_it(
    real_touch, source, hunk, unplaced
):
    t = real_touch(_Index(_rows_of(source, "src/a.py")), _file_diff("src/a.py", *hunk), files=[])
    runs = unplaced_runs(t.unmapped, t.changes, definitions=t.gate_rows[1], touched=t.touched_rows)
    assert [f"{p}:{n}" for p, n in runs] == unplaced


@pytest.mark.parametrize(
    ("hunk", "unplaced"),
    [
        # a closing brace at column 0 is no new statement: the run is `f`'s
        (("@@ -2,1 +2,4 @@", "   return 1;", "+}", "+", "+int g(void) {"), []),
        # a definition at column 0 after `f`'s last line is one
        (
            ("@@ -2,2 +2,4 @@", "-  return 1;", "+  return 2;", " }", "+", "+int g(void) {"),
            ["src/a.cc:4"],
        ),
    ],
)
def test_a_raw_diffs_cpp_run_at_column_0_is_listed_unless_it_closes_a_bracket(
    real_touch, hunk, unplaced
):
    index = _Index([_row("f", "src/a.cc", 1, 3)])
    t = real_touch(index, _file_diff("src/a.cc", *hunk), files=[])
    runs = unplaced_runs(t.unmapped, t.changes, definitions=t.gate_rows[1], touched=t.touched_rows)
    assert [f"{p}:{n}" for p, n in runs] == unplaced


def test_a_run_with_a_new_side_is_named_once_by_its_first_line():
    """A file whose new side was read has the lines it adds placed there, and no run is
    held on the old side: each run that holds a line left is named once by its first line,
    whether that line is left or not: a replacement by its first old line, an insertion by
    its first new line."""
    diff = _file_diff(
        "src/a.py", "@@ -1,2 +1,2 @@", "-import os", "-import re", "+import sys", "+import re"
    )
    diff += "@@ -14,0 +15,3 @@\n+a\n+b\n+c\n"
    _, _, changes = _parse_unified_diff_full(diff)
    unmapped: dict[str, list[tuple[int, int, Side]]] = {
        "src/a.py": [(2, 2, "removed"), (1, 2, "added"), (16, 17, "added")]
    }
    read = {"src/a.py"}
    assert unplaced_runs(unmapped, changes, new_side=read) == [("src/a.py", 1), ("src/a.py", 15)]
    assert unplaced_runs({"src/a.py": [(1, 1, "added")]}, changes, new_side=read) == [
        ("src/a.py", 1)
    ]


def test_a_neighbour_at_a_changed_call_site_folds_last():
    """With room for one neighbour, the one the change calls on a rewritten line is drawn,
    ahead of one joined by a stronger edge."""
    symbols = {k: Symbol(f"m::{k}", "src/x.py", i + 1) for i, k in enumerate("abcd")}
    sites = [
        Site("a", "b", "src/x.py", 2, 1.0, "scip"),
        Site("a", "c", "src/x.py", 3, 0.5, "treesitter"),
        Site("d", "a", "src/y.py", 9, 0.9, "scip"),
    ]
    graph = change_graph(
        ["a"],
        sites,
        symbols=symbols,
        old_lines={"src/x.py": [(3, 3)]},
        new_lines={},
        title="t",
        pr_number=0,
        merged=False,
        max_nodes=3,
        max_edges=10,
    )
    assert [n.key for n in graph.nodes] == ["a", "c"] and graph.omitted_nodes == 2
    assert [(e.src, e.dst, e.style) for e in graph.edges] == [("a", "c", "thick")]
