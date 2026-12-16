"""`code.read` with `prefix`: a scope bundle within its token budget, planned from
estimates and held to the budget by an exact pass over the reply's text."""

from __future__ import annotations

import asyncio
import json
import math
import random
import re
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest
from hypothesis import HealthCheck, given
from hypothesis import settings as hsettings
from hypothesis import strategies as st
from pydantic import ValidationError as ModelValidationError

from server.code.api.models_diagram import CodeDiagramInput
from server.code.api.models_navigation import OUTLINE_DEFAULT_KINDS
from server.code.api.models_read import CodeReadInput, CodeReadOutput, CountBlock
from server.code.app import read_bundle, result_lessons
from server.code.app.diagram.handler import normalized_args
from server.code.app.index import gitrepo
from server.code.domain import bundle
from server.code.domain.bundle import Budget, FilePlan, Scope, Unit
from server.code.domain.extract.lang_reference import REFERENCE_LANG
from server.code.domain.git_blob import blob_sha
from server.code.domain.units import estimate_json_tokens, reply_chars
from server.code.store.index.edges import CALLER_COUNT_IDS_MAX
from server.core import ch_params
from server.core.errors import (
    BackendUnavailableError,
    LoomServerError,
    NotFoundError,
    ValidationError,
)
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape
from server.settings import settings
from tests.unit.code_bundle_fakes import GIT_DIR, HEAD, Env, FakeRepo, World, install, py_file

# ---- fixtures over the fake index, and reply checks


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, world: World) -> Env:
    return install(monkeypatch, world)


def dumped(out: CodeReadOutput) -> dict[str, Any]:
    return out.model_dump(mode="json")


def assert_within(out: CodeReadOutput, budget: Budget, *, notes: list[Any] | None = None) -> None:
    """Within the budget as the transport writes the reply: with `notes`, the request's
    recorded notes, as its `degraded` list."""
    reply = dumped(out)
    if said := [n for n in notes or [] if isinstance(n, str)]:
        reply["degraded"] = said
    assert out.bundle is not None
    assert bundle.reply_tokens(reply) <= out.bundle.total_tokens <= budget.effective
    if budget.max_chars is not None:
        assert reply_chars(reply) <= budget.max_chars
    for f in out.bundle.files:  # every `tokens` recomputes from the reply
        assert f.tokens == bundle.block_tokens(f.path, f.text)


def plan(files: list[FilePlan], budget: Budget, reserve_env: int, whole_env: int) -> None:
    """`bundle.plan` as a bundle runs it, all whole when `bundle.fits_whole` says so."""
    all_whole = bundle.fits_whole(files, budget, reserve_env, whole_env)
    bundle.plan(files, budget, reserve_env, all_whole=all_whole)


def sent_budgets(refusal: ValidationError) -> tuple[int, int] | None:
    """The least and the largest `token_budget` a refusal names, None when it names none."""
    if str(refusal).startswith("no token_budget leaves room"):
        return None
    found = re.search(r"; send one from (\d+) to (\d+)$", str(refusal))
    assert found is not None, str(refusal)
    return int(found[1]), int(found[2])


# ---- under budget


def test_a_scope_under_budget_is_every_file_whole(env: Env) -> None:
    texts = {}
    for i in range(3):
        text, units = py_file([f"f{i}", f"g{i}"])
        env.world.add(f"src/pkg/m{i}.py", text, units=units)
        texts[f"src/pkg/m{i}.py"] = text
    env.world.add("src/other.py", "x = 1\n")
    out = env.call(prefix="src/pkg/")
    assert out.bundle is not None and out.results == []
    assert [(f.path, f.mode, f.text) for f in out.bundle.files] == [
        (p, "full", t) for p, t in sorted(texts.items())
    ]
    assert all(f.blob == blob_sha(f.text.encode()) for f in out.bundle.files)
    summary = out.bundle.summary
    assert summary.startswith("src/pkg/: 3 files, est. ")
    assert "every file in full; 0 left out" in summary and "code.read path=" not in summary
    assert out.bundle.left_out == [] and out.bundle.left_out_count == 0
    assert out.bundle.budget == 16_000 and out.bundle.fill == 1.0
    assert "35 %" in out.bundle.tokenizer and "locally" in out.bundle.local_note
    assert out.as_of == {"commit": HEAD, "branch": "main", "status": "fresh"}
    assert_within(out, bundle.budget_for(None, mcp=False))
    (trace,) = env.traces
    assert trace["route"] == "prefix_bundle" and trace["path_prefix"] == "src/pkg/"
    assert trace["abstain"] is False and trace["retrieval_risk"] == "low"
    assert trace["returned_paths"] == sorted(texts)


def test_a_file_without_chunks_is_read_whole(env: Env) -> None:
    # The chunker keeps no run under 40 characters, so an empty `__init__.py` and an
    # `x = 1` module (one declaration) index no chunk; their blobs are read as any other.
    env.world.add("pkg/__init__.py", "", chunks=0)
    env.world.add("pkg/const.py", "x = 1\n", chunks=0, declarations=1)
    texts = {"pkg/__init__.py": "", "pkg/const.py": "x = 1\n"}
    text, units = py_file(["f"])
    env.world.add("pkg/a.py", text, units=units)
    texts["pkg/a.py"] = text
    out = env.call(prefix="pkg/")
    assert out.bundle is not None
    assert [(f.path, f.mode, f.text) for f in out.bundle.files] == [
        (p, "full", t) for p, t in sorted(texts.items())
    ]
    assert out.bundle.left_out == [] and out.bundle.left_out_count == 0
    assert "every file in full; 0 left out" in out.bundle.summary
    counts = env.call(prefix="pkg/", count_only=True).counts
    assert counts is not None and counts.fits is True


def _declared_only(world: World, path: str, fan_in: int) -> None:
    """A generated file the index declares without its text: its units, no chunks."""
    names = [f"get{i}" for i in range(12)]
    text, units = py_file(names, body=30, width=40)
    world.add(path, text, units=units, fan_in=dict.fromkeys(names, fan_in), chunks=0)


def test_a_file_declared_without_its_text_is_its_outline(env: Env) -> None:
    # Its units are called most, yet it carries no body; the empty `__init__.py` and the
    # files with chunks beside it are read whole.
    _declared_only(env.world, "pkg/types_pb2.py", 1_000)
    env.world.add("pkg/__init__.py", "", chunks=0)
    text, units = py_file(["f"])
    env.world.add("pkg/a.py", text, units=units, fan_in={"f": 1})
    out = env.call(prefix="pkg/")
    assert out.bundle is not None and out.bundle.left_out_count == 0
    files = {f.path: f for f in out.bundle.files}
    assert {p: f.mode for p, f in files.items()} == {
        "pkg/__init__.py": "full",
        "pkg/a.py": "full",
        "pkg/types_pb2.py": "outline",
    }
    lines = files["pkg/types_pb2.py"].text.split("\n")
    assert len(lines) == 12 and not [line for line in lines if line.startswith("--- body")]
    assert files["pkg/__init__.py"].text == "" and files["pkg/a.py"].text == text
    counts = env.call(prefix="pkg/", count_only=True).counts
    assert counts is not None and counts.fits is False  # not every file whole


def test_a_file_outside_the_entrys_prefixes_is_left_out_of_the_bundle(
    monkeypatch: pytest.MonkeyPatch, env: Env
) -> None:
    # The statement is asked to keep to the entry's prefixes; a row it returns past them
    # (this fake returns every row) is dropped before the bundle counts or plans it.
    entry = SimpleNamespace(path_prefixes=("src/",))
    monkeypatch.setattr(read_bundle, "repo_for_namespace", lambda *_: entry)
    env.world.add("src/a.py", "x = 1\n")
    env.world.add("src/b.py", "y = 2\n")
    env.world.add("vendor/c.py", "z = 3\n")
    out = env.call(prefix="")
    assert out.bundle is not None and env.world.indexed == [("src/",)]
    assert [f.path for f in out.bundle.files] == ["src/a.py", "src/b.py"]
    assert out.bundle.left_out == [] and out.bundle.left_out_count == 0
    assert out.bundle.summary.startswith("(root): 2 files, est. ")
    assert env.traces[-1]["returned_paths"] == ["src/a.py", "src/b.py"]


def test_a_bundle_carries_no_lessons(env: Env) -> None:
    env.world.add("a.py", "x = 1\n")
    out = env.call(prefix="")
    # Lessons attach to the paths of `results`, which a bundle leaves empty.
    assert out.results == [] and result_lessons.read_paths(CodeReadInput(prefix=""), out) == []
    assert out.bundle is not None and out.bundle.summary.startswith("(root): 1 file, est. ")


# ---- over budget


def over_budget_world(world: World, body: int = 30) -> None:
    # One file per child directory, each a dozen functions; `b0` is called most.
    for d, n in (("a", 2), ("b", 12), ("c", 3)):
        names = [f"{d}{i}" for i in range(12)]
        text, units = py_file(names, body=body, width=40)
        world.add(
            f"pkg/{d}/mod.py",
            text,
            units=units,
            fan_in={name: (n * 10 if i == 0 else i % 3) for i, name in enumerate(names)},
        )
    world.add("pkg/top.py", "VALUE = 1\n")


def test_over_budget_every_kept_file_has_its_outline_and_bodies_go_by_fan_in(env: Env) -> None:
    over_budget_world(env.world)
    out = env.call(prefix="pkg/", token_budget=2_500)
    assert out.bundle is not None
    budget = bundle.budget_for(2_500, mcp=False)
    assert_within(out, budget)
    outlined = [f for f in out.bundle.files if f.mode == "outline"]
    assert outlined
    for f in outlined:
        prefix = f.path.split("/")[1]
        lines = f.text.split("\n")
        declared = [line for line in lines if line.split(" ")[1:2] == ["function"]]
        assert len(declared) == 12  # the whole outline, every declaration
        assert all(name.startswith(prefix) for name in (d.split(" ")[2] for d in declared))
    bodies = [
        (int(line.rsplit("fan-in ", 1)[1].rstrip(")")), f.path, line)
        for f in outlined
        for line in f.text.split("\n")
        if line.startswith("--- body ")
    ]
    assert bodies, "the budget leaves room for the hottest bodies"
    carried = {b[2].split(" ")[3] for b in bodies}
    assert "b0" in carried  # fan-in 120, the most called
    # Bodies go by fan-in: every body here has as many lines, so no unit of an outlined
    # file that is not carried is called more than the least-called body carried.
    uncarried = [
        env.world.calls[f"py:{f.path}:{name}"]
        for f in outlined
        for line in f.text.split("\n")
        if line.split(" ")[1:2] == ["function"]
        and (name := line.split(" ")[2].removesuffix("(x)")) not in carried
    ]
    assert uncarried and max(uncarried) <= min(b[0] for b in bodies)
    summary = out.bundle.summary
    assert "outline with" in summary and "bodies by fan-in" in summary


def test_fan_in_batches_of_long_paths_fit_their_parameters(env: Env) -> None:
    # 400 units under 199-character paths: their definitions render past one form field
    # while the ids stay under CALLER_COUNT_IDS_MAX, so the reads split by bytes.
    for i in range(40):
        names = [f"f{i}_{j}" for j in range(10)]
        text, units = py_file(names)
        env.world.add(f"{'deep/' * 32}m{i:02}.py", text, units=units, fan_in={names[0]: i + 1})
    out = env.call(prefix="deep/", token_budget=8_000)
    assert out.bundle is not None
    reads = env.world.caller_reads
    assert len(reads) > 1 and sum(map(len, reads)) == 400
    for definitions in reads:
        ids = list(definitions)
        assert len(ids) <= CALLER_COUNT_IDS_MAX
        assert ch_params.fits(ids) and ch_params.fits([definitions[s] for s in ids])
    fan_in = [
        int(line.rsplit("fan-in ", 1)[1].rstrip(")"))
        for f in out.bundle.files
        for line in f.text.split("\n")
        if line.startswith("--- body ")
    ]
    assert fan_in and max(fan_in) == 40  # counted, and the most-called body carried


def test_fan_in_batches_keep_a_units_ids_together_within_both_bounds() -> None:
    def unit(path: str, line: int, ids: int) -> Unit:
        return Unit(path, line, line + 1, "f", tuple(f"{path}#{line}#{k}" for k in range(ids)))

    long = [unit(f"{'d/' * 150}m.py", n, 3) for n in range(1, 301)]
    short = [unit("a.py", n, 1) for n in range(1, 802)]
    for units in (long, short):
        batches = read_bundle._caller_count_batches(units)
        assert len(batches) > 1
        assert [k for b in batches for k in b] == [i for u in units for i in u.ids]
        for b in batches:
            assert len(b) <= CALLER_COUNT_IDS_MAX
            assert ch_params.fits(list(b)) and ch_params.fits(list(b.values()))
        where = {i: n for n, b in enumerate(batches) for i in b}
        assert all(len({where[i] for i in u.ids}) == 1 for u in units)


def test_over_budget_a_file_declared_without_its_text_takes_no_body(env: Env) -> None:
    # Its outline fits in the room the hand-written outlines and bodies leave.
    over_budget_world(env.world)
    _declared_only(env.world, "pkg/gen/types_pb2.py", 1_000)
    out = env.call(prefix="pkg/", token_budget=8_000)
    assert out.bundle is not None
    assert_within(out, bundle.budget_for(8_000, mcp=False))
    files = {f.path: f for f in out.bundle.files}
    generated = files["pkg/gen/types_pb2.py"]
    assert generated.mode == "outline" and "--- body" not in generated.text
    bodies = [
        line.split(" ")[3]
        for f in files.values()
        for line in f.text.split("\n")
        if line.startswith("--- body ")
    ]
    assert "b0" in bodies  # the most-called hand-written unit


def test_a_generated_outline_takes_only_the_room_hand_written_code_leaves(env: Env) -> None:
    # A generated module of 1,000 getters, each called from 1,000 sites, declared without
    # its text: its outline alone would take about 9,400 of the ~10,400 tokens an MCP
    # bundle has for files at the default budget, leaving the hottest hand-written body
    # (b0, about 1,550) no room whether the outline ranked first or after the others.
    over_budget_world(env.world, body=100)
    names = [f"get_field_{i:04}" for i in range(1_000)]
    text, units = py_file(names, body=1, width=10)
    env.world.add(
        "pkg/gen/api_pb2.py", text, units=units, fan_in=dict.fromkeys(names, 1_000), chunks=0
    )
    out = env.call(prefix="pkg/", mcp=True)
    assert out.bundle is not None
    assert_within(out, bundle.budget_for(None, mcp=True))
    assert not [i for read in env.world.caller_reads for i in read if "/gen/" in i]
    files = {f.path: f for f in out.bundle.files}
    assert {p: f.mode for p, f in files.items()} == {
        "pkg/a/mod.py": "outline",
        "pkg/b/mod.py": "outline",
        "pkg/c/mod.py": "outline",
        "pkg/top.py": "full",
    }
    bodies = [
        line.split(" ")[3]
        for f in files.values()
        for line in f.text.split("\n")
        if line.startswith("--- body ")
    ]
    assert "b0" in bodies
    assert [(r.path, r.reason) for r in out.bundle.left_out] == [("pkg/gen/api_pb2.py", "budget")]


def test_a_generated_file_sorting_first_takes_no_hand_written_outline_rows(env: Env) -> None:
    # 9,000 declarations in a generated module, past the 8,726 rows an MCP bundle reads,
    # beside a hand-written file that sorts after it: the hand-written rows are read
    # first, so that file keeps its outline and its hottest body, and the generated one
    # gets the rows left, which its outline does not fit.
    names = [f"set_field_{i:04}" for i in range(9_000)]
    text, units = py_file(names, body=1, width=1)
    env.world.add("svc/api_pb2.py", text, units=units, fan_in=dict.fromkeys(names, 1_000), chunks=0)
    hand = [f"c{i}" for i in range(12)]
    text, units = py_file(hand, body=100, width=40)
    fan_in = {name: 50 if i == 0 else 1 for i, name in enumerate(hand)}
    env.world.add("svc/customizations.py", text, units=units, fan_in=fan_in)
    budget = bundle.budget_for(None, mcp=True)
    out = env.call(prefix="svc/", mcp=True)
    assert out.bundle is not None
    assert_within(out, budget)
    assert env.world.outline_rows == bundle.outline_rows_max(budget) == 8_726
    (carried,) = out.bundle.files
    assert carried.path == "svc/customizations.py" and carried.mode == "outline"
    lines = carried.text.split("\n")
    assert [line.split(" ")[2] for line in lines if line.split(" ")[1:2] == ["function"]] == [
        f"{name}(x)" for name in hand
    ]
    assert [line.split(" ")[3] for line in lines if line.startswith("--- body ")][:1] == ["c0"]
    assert [(r.path, r.reason) for r in out.bundle.left_out] == [("svc/api_pb2.py", "budget")]
    said = "outline rows capped at svc/api_pb2.py, generated files after it have none"
    assert said in out.bundle.summary


def test_the_exact_pass_leaves_out_a_generated_outline_first() -> None:
    # Over by a little at its exact cost: the outline of the file declared without its
    # text goes before the hand-written file whole is made an outline.
    text, units_ = py_file(["f"], body=300)
    hand = FilePlan("hand.py", "a" * 40, len(text), text.count("\n"), True, ["1-302 function f(x)"])
    hand.units = [Unit("hand.py", 1, 302, "f", ("f",), 5)]
    hand.text, hand.mode, hand.score = text, "full", 5
    gen = FilePlan("gen_pb2.py", "b" * 40, 50_000, 2_000, False, ["1-1 function g(x)"] * 200)
    gen.mode, gen.declared_only = "outline", True
    budget = bundle.budget_for(None, mcp=False)
    scope = Scope(prefix="", files=2, tokens=0, expected_output=0, no_mirror=False)
    skeleton = (budget.effective - bundle.block_tokens("hand.py", text) - 100, 400)
    fitted = bundle.fit([hand, gen], budget, scope, skeleton, skeleton)
    assert [(r["path"], r["mode"]) for r in fitted.files] == [("hand.py", "full")]
    assert [(r["path"], r["reason"]) for r in fitted.left_out] == [("gen_pb2.py", "budget")]


def prose(size: int) -> str:
    line = "Plain words in a paragraph of documentation.\n"
    return (line * (size // len(line) + 1))[:size]


def test_over_budget_files_without_declarations_go_whole_smallest_first(env: Env) -> None:
    # Markdown has no outline to keep: the files that fit are carried whole, the smallest
    # first, and the rest are left out for the budget.
    for i in range(30):
        env.world.add(f"docs/p{29 - i:02}.md", prose(1_000 + 300 * i), lang="markdown")
    out = env.call(prefix="docs/")
    assert out.bundle is not None
    budget = bundle.budget_for(None, mcp=False)
    assert_within(out, budget)
    cost = {p: bundle.file_cost_estimate(p, f["size_bytes"]) for p, f in env.world.files.items()}
    by_size = sorted(cost, key=lambda p: (cost[p], p))
    carried = [f.path for f in out.bundle.files]
    assert carried and {f.mode for f in out.bundle.files} == {"full"}
    assert sorted(carried, key=by_size.index) == by_size[: len(carried)]
    assert all(f.text == prose(env.world.files[f.path]["size_bytes"]) for f in out.bundle.files)
    assert out.bundle.left_out_count == 30 - len(carried) > 0
    assert {r.reason for r in out.bundle.left_out} == {"budget"}
    assert sum(cost[p] for p in carried) > budget.effective // 2  # the budget is used


def test_over_budget_an_empty_init_beside_code_is_whole(env: Env) -> None:
    # The one body is too long for the budget, so the outline leaves room: the empty
    # `__init__.py` and a module of no declarations are carried whole beside it.
    lines = ["def big(x):", *(f"    y = '{'v' * 50}'  # {i}" for i in range(400)), "    return y"]
    env.world.add("pkg/big.py", "\n".join(lines) + "\n", units=[("big", 1, len(lines))])
    env.world.add("pkg/__init__.py", "", chunks=0)
    env.world.add("pkg/top.py", "VALUE = 1\n", chunks=0, declarations=0)
    out = env.call(prefix="pkg/", token_budget=2_500)
    assert out.bundle is not None
    assert_within(out, bundle.budget_for(2_500, mcp=False))
    files = {f.path: f for f in out.bundle.files}
    assert {p: f.mode for p, f in files.items()} == {
        "pkg/__init__.py": "full",
        "pkg/big.py": "outline",
        "pkg/top.py": "full",
    }
    assert files["pkg/__init__.py"].text == "" and files["pkg/top.py"].text == "VALUE = 1\n"
    assert "--- body" not in files["pkg/big.py"].text and out.bundle.left_out_count == 0


@pytest.mark.parametrize("prefix", ["lib/", "lib"])
def test_left_out_rows_give_path_tokens_and_reason(env: Env, prefix: str) -> None:
    for i in range(40):
        text, units = py_file([f"f{i}"], body=60, width=60)
        env.world.add(f"lib/sub{i % 3}/m{i:02}.py", text, units=units)
    out = env.call(prefix=prefix, token_budget=1_500)
    assert out.bundle is not None
    assert_within(out, bundle.budget_for(1_500, mcp=False))
    shown = out.bundle.left_out
    assert out.bundle.left_out_count == 40 - len(out.bundle.files) > 0
    assert [r.path for r in shown] == sorted(r.path for r in shown)
    for r in shown:
        f = env.world.files[r.path]
        assert r.reason == "budget"
        assert r.tokens == bundle.file_cost_estimate(r.path, f["size_bytes"])
    summary = out.bundle.summary
    first = min([f.path for f in out.bundle.files if f.mode == "outline"] + [r.path for r in shown])
    assert f'code.read path="{first}" with start_line and end_line' in summary
    # Outlines are kept in path order (no fan-in), so sub2 holds the most left-out tokens.
    assert 0 < len(shown) < out.bundle.left_out_count  # the rest past the rows' room
    carried = {f.path for f in out.bundle.files}
    by_child: dict[str, int] = {}
    for path, row in env.world.files.items():
        if path not in carried:
            child = path.rsplit("/", 1)[0] + "/"
            by_child[child] = by_child.get(child, 0) + bundle.file_cost_estimate(
                path, row["size_bytes"]
            )
    most = min(by_child, key=lambda c: (-by_child[c], c))
    assert most == "lib/sub2/"
    assert f'prefix="{most}" (count_only=true sizes them)' in summary
    assert f"{out.bundle.left_out_count:,} left out" in summary


@pytest.mark.parametrize(
    ("prefix", "path", "child"),
    [
        ("lib/", "lib/sub/m.py", "lib/sub/"),
        ("lib/", "lib/m.py", ""),
        ("lib", "lib/sub/deeper/m.py", "lib/sub/"),
        ("lib", "lib/m.py", ""),
        ("lib", "lib_x/sub/m.py", "lib_x/"),
        ("lib", "lib_x.py", ""),
        ("src/li", "src/lib/a/m.py", "src/lib/"),
        ("src/li", "src/li/a/m.py", "src/li/a/"),
        ("", "a/m.py", "a/"),
        ("", "m.py", ""),
    ],
)
def test_the_child_a_summary_names_is_narrower_than_the_scope(
    prefix: str, path: str, child: str
) -> None:
    assert bundle.named_child(prefix, path) == child


def test_the_next_call_names_only_a_file_the_range_read_serves(env: Env) -> None:
    # An empty `__init__.py` has no chunks, so the range read does not serve it; a
    # declared-only generated file has its declarations and no chunks either. Bodies the
    # budget cannot all carry leave less room than one of them costs, so not all of the
    # empty files, which cost more than a body together, are carried whole.
    over_budget_world(env.world)
    for i in range(14):
        env.world.add(f"pkg/0/d{i:02}/__init__.py", "", chunks=0)
    text, units = py_file([f"g{i}" for i in range(12)], body=30, width=40)
    env.world.add("pkg/0/gen_pb2.py", text, units=units, chunks=0)
    out = env.call(prefix="pkg/", token_budget=4_000)
    assert out.bundle is not None
    assert out.bundle.left_out_count == len(out.bundle.left_out)  # every row shown
    modes = {f.path: f.mode for f in out.bundle.files}
    named = [p for p, m in modes.items() if m == "outline"]
    named += [r.path for r in out.bundle.left_out]
    unserved = [p for p in named if not env.world.files[p]["chunk_count"]]
    assert "pkg/0/gen_pb2.py" in unserved
    assert [p for p in unserved if p.endswith("/__init__.py")]
    first = min(p for p in named if env.world.files[p]["chunk_count"])
    assert max(unserved) < first  # each would sort first
    assert f'code.read path="{first}" with start_line and end_line' in out.bundle.summary


def test_a_count_of_one_takes_the_singular_and_the_bound_stays_the_longest() -> None:
    scope = Scope(
        prefix="a/", files=1, tokens=1, expected_output=1, no_mirror=False, fan_in_units=(1, 1)
    )
    budget = bundle.budget_for(None, mcp=False)
    said = bundle.summary(
        scope, budget, full=0, outline=1, bodies=1, left=0, unread=1, first="", child=""
    )
    assert said.startswith("a/: 1 file, est. 1 token within ")
    assert ": 0 full, 1 outline with 1 body by fan-in; 0 left out" in said
    assert "; 1 expected-output file not included" in said
    assert "; 1 file with unreadable source as outline;" in said
    assert said.endswith("; fan-in read for 1 of 1 unit.")
    assert len(bundle.summary_bound("a/", budget, files=1, tokens=1, widest=0)) > len(said)


def test_numbers_carry_thousands_separators_and_the_whole_summary_fits_its_reserve() -> None:
    prefix = "p" * 199 + "/"
    scope = Scope(
        prefix=prefix,
        files=1_234,
        tokens=61_200,
        expected_output=99_999,
        no_mirror=False,
        fan_in_units=(4_000, 5_000),
        outline_capped=prefix + "x",
    )
    budget = bundle.budget_for(30_000, mcp=True)
    bound = bundle.summary_bound(prefix, budget, files=1_234, tokens=61_200, widest=250)
    assert "1,234 files, est. 61,200 tokens over 12,000" in bound
    assert "budget clamped to 12,000 over MCP" in bound
    assert "1,234 outline with 8,726 bodies by fan-in" in bound
    assert "fan-in read for 4,000 of 8,726 units" in bound
    assert "9,999,999 expected-output files not included" in bound
    # Every file whole, with a 200-character prefix: within what a count reserves for it.
    whole = bundle.summary(
        scope, budget, full=2_000, outline=0, bodies=0, left=0, unread=0, first="", child=""
    )
    assert "every file in full; 0 left out" in whole and "fan-in" not in whole
    assert len(whole) <= bundle.SUMMARY_PLAN_CHARS < len(bound)
    assert bundle.whole_summary_reserve(prefix, budget) == bundle.SUMMARY_PLAN_CHARS
    # A longer prefix: the reserve is the longest whole summary, every clause it can carry.
    long = '"q' * 400 + "/"
    longest = bundle.summary(
        Scope(prefix=long, files=2_000, tokens=12_000, expected_output=1_234_567, no_mirror=True),
        budget,
        full=2_000,
        outline=0,
        bodies=0,
        left=0,
        unread=0,
        first="",
        child="",
    )
    assert bundle.whole_summary_reserve(long, budget) >= len(json.dumps(longest)) - 2


@pytest.mark.parametrize(("token_budget", "mcp"), [(500, False), (64_000, False), (500, True)])
def test_the_bound_from_counts_is_no_shorter_than_a_summary_the_bundle_writes(
    token_budget: int, mcp: bool
) -> None:
    # Every clause a bundle can write, each number as large as it reaches at this budget,
    # each path as long as the scope's longest when escaped.
    budget = bundle.budget_for(token_budget, mcp=mcp)
    path = 'src/\u00e9"\t' * 30 + "\U0001f600.py"
    files, tokens, units = 2_000, 61_200, bundle.outline_rows_max(budget)
    bound = bundle.summary_bound(
        "src/", budget, files=files, tokens=tokens, widest=bundle.escaped_len(path)
    )
    capped = (
        Scope(
            prefix="src/",
            files=files,
            tokens=tokens,
            expected_output=9_999_999,
            no_mirror=True,
            fan_in_units=(4_000, units),
            outline_capped=path,
            outline_capped_generated=generated,
        )
        for generated in (False, True)
    )
    plain = Scope(prefix="src/", files=files, tokens=tokens, expected_output=0, no_mirror=False)
    for scope in (*capped, plain):
        said = bundle.summary(
            scope,
            budget,
            full=files,
            outline=files,
            bodies=units,
            left=files,
            unread=files,
            first=path,
            child=path,
        )
        for ascii_ in (False, True):
            assert len(json.dumps(said, ensure_ascii=ascii_)) <= len(
                json.dumps(bound, ensure_ascii=ascii_)
            )


def test_promotion_makes_a_file_whole_when_that_is_cheaper() -> None:
    # Bodies cover the whole file: whole costs less than outline plus bodies.
    text, units_ = py_file([f"f{i}" for i in range(8)], body=4)
    hot = FilePlan("hot.py", "a" * 40, len(text), text.count("\n"), True)
    hot.outline = [f"{s}-{e} function {n}(x)" for n, s, e in units_]
    hot.units = [Unit("hot.py", s, e, n, (n,), 50) for n, s, e in units_]
    hot.score = 400
    cold = FilePlan("cold.py", "b" * 40, 200_000, 4_000, True)
    cold.outline = ["1-4000 function big(x)"]
    cold.units = [Unit("cold.py", 1, 4_000, "big", ("big",), 0)]
    budget = bundle.budget_for(3_000, mcp=False)
    plan([hot, cold], budget, 400, 300)
    assert hot.mode == "full" and hot.bodies == []
    assert cold.mode == "outline" and cold.bodies == []


# ---- MCP and HTTP budgets


@pytest.mark.parametrize(
    ("requested", "mcp", "budget", "fill", "effective", "clamped"),
    [
        (30_000, True, 20_000, 0.85, 12_000, True),
        (None, True, 16_000, 0.85, 12_000, True),
        (10_000, True, 10_000, 0.85, 8_500, False),
        (None, False, 16_000, 1.0, 16_000, False),
        (64_000, False, 64_000, 1.0, 64_000, False),
    ],
)
def test_budgets_by_transport(
    requested: int | None, mcp: bool, budget: int, fill: float, effective: int, clamped: bool
) -> None:
    b = bundle.budget_for(requested, mcp=mcp)
    assert (b.budget, b.fill, b.effective, b.clamped) == (budget, fill, effective, clamped)
    assert b.max_chars == (48_000 if mcp else None)


def test_mcp_clamps_the_budget_and_says_so(env: Env) -> None:
    over_budget_world(env.world)
    out = env.call(mcp=True, prefix="pkg/", token_budget=30_000)
    assert out.bundle is not None
    assert (out.bundle.budget, out.bundle.fill) == (20_000, 0.85)
    assert "budget clamped to 12,000 over MCP" in out.bundle.summary
    assert_within(out, bundle.budget_for(30_000, mcp=True))
    out = env.call(mcp=True, prefix="pkg/", token_budget=10_000)
    assert out.bundle is not None and "clamped" not in out.bundle.summary


def test_http_takes_64000(env: Env) -> None:
    env.world.add("a.py", "x = 1\n")
    out = env.call(prefix="", token_budget=64_000)
    assert out.bundle is not None and out.bundle.budget == 64_000
    with pytest.raises(ModelValidationError):
        CodeReadInput(prefix="", token_budget=64_001)


def _yaml_world(world: World) -> None:
    for i in range(60):
        world.add(f"conf/c{i:02}.yaml", "".join(f"key{j}: value-{j}\n" for j in range(400)))


def _quotes_world(world: World) -> None:
    line = 'say("\\t\u00e9\u4e2d\u2603")\t# "q"\n'
    for i in range(60):
        world.add(f"q/m{i:02}.py", line * 300)


def _long_paths_world(world: World) -> None:
    for i in range(600):
        world.add(f"d/{i:03}" + "p" * 990 + ".py", "x = 1\n" * 2_000)


@pytest.mark.parametrize("build", [_yaml_world, _quotes_world, _long_paths_world])
def test_an_mcp_reply_stays_within_its_characters(
    monkeypatch: pytest.MonkeyPatch, build: Any
) -> None:
    world = World()
    build(world)
    env = install(monkeypatch, world)
    out = env.call(mcp=True, prefix="", token_budget=20_000)
    budget = bundle.budget_for(20_000, mcp=True)
    assert_within(out, budget)
    assert reply_chars(dumped(out)) <= 48_000


def test_the_character_cap_demotes_before_the_token_one() -> None:
    # Text of \uXXXX escapes: 6 characters each, about 1.5 tokens at 4 characters a token.
    text = "\u4e2d" * 4_000
    files = []
    for i in range(6):
        f = FilePlan(f"m{i}.txt", "a" * 40, len(text.encode()), 1, True, ["1-1 function x"])
        f.text, f.mode = text, "full"
        files.append(f)
    budget = Budget(20_000, 20_000, 1.0, 20_000, False, 48_000)
    scope = Scope(prefix="", files=6, tokens=0, expected_output=0, no_mirror=False)
    fitted = bundle.fit(files, budget, scope, (100, 400), (80, 320))
    assert fitted.total < budget.effective  # tokens had room
    full = [r for r in fitted.files if r["mode"] == "full"]
    assert 0 < len(full) < 6  # the character cap demoted some
    chars = 400 + sum(reply_chars(r) + 2 for r in fitted.files) + reply_chars(fitted.left_out)
    assert chars <= 48_000


# ---- property


def _plans(draw: Any) -> list[dict[str, Any]]:
    n = draw(st.integers(1, 300))
    alphabet = st.sampled_from(["a", "b", " ", '"', "\\", "\t", "\u00e9", "\u4e2d", "\U0001f600"])
    out = []
    for i in range(n):
        ext = draw(st.sampled_from(["py", "yaml", "sql", "md", "txt", "sh"]))
        lines = draw(st.integers(1, 120))
        width = draw(st.integers(0, 90))
        char = draw(alphabet)
        n_units = draw(st.integers(0, 6))
        fan = draw(st.lists(st.integers(0, 50), min_size=n_units, max_size=n_units))
        out.append(
            {
                "path": f"s{i % 7}/f{i:03}{char if char.isalnum() else ''}.{ext}",
                "lines": lines,
                "width": width,
                "char": char,
                "fan": fan,
                # One file in ten has no blob on the mirror, one in ten no chunks.
                "stored": draw(st.integers(0, 9)) > 0,
                "chunks": int(draw(st.integers(0, 9)) > 0),
            }
        )
    return out


@st.composite
def scopes(draw: Any) -> tuple[list[dict[str, Any]], int, bool]:
    return _plans(draw), draw(st.integers(500, 64_000)), draw(st.booleans())


def _world_of(plans: list[dict[str, Any]]) -> World:
    world = World()
    for p in plans:
        lines = [p["char"] * p["width"] + f" {j}" for j in range(p["lines"])]
        step = max(1, p["lines"] // max(len(p["fan"]), 1))
        units = [
            (f"u{k}", 1 + k * step, min(p["lines"], (k + 1) * step))
            for k in range(len(p["fan"]))
            if 1 + k * step <= p["lines"]
        ]
        world.add(
            p["path"],
            "\n".join(lines) + "\n",
            units=units,
            fan_in={f"u{k}": f for k, f in enumerate(p["fan"])},
            stored=p["stored"],
            chunks=p["chunks"],
        )
    return world


@hsettings(
    max_examples=40,
    deadline=None,
    # Each example installs its fakes in a `monkeypatch.context()` of its own.
    suppress_health_check=[
        HealthCheck.too_slow,
        HealthCheck.data_too_large,
        HealthCheck.function_scoped_fixture,
    ],
)
@given(scopes())
def test_any_scope_fits_its_budget_and_plans_the_same_twice(
    monkeypatch: pytest.MonkeyPatch, scope: tuple[list[dict[str, Any]], int, bool]
) -> None:
    plans, token_budget, mcp = scope
    budget = bundle.budget_for(token_budget, mcp=mcp)
    replies = []
    for _ in range(2):
        world = _world_of(plans)
        with monkeypatch.context() as m:
            env = install(m, world)
            try:
                out = env.call(mcp=mcp, prefix="", token_budget=token_budget)
            except ValidationError as e:  # too small a budget for the reply's own fields
                assert "leaves no room" in str(e) and token_budget < 4_000
                return
        assert_within(out, budget)
        assert out.bundle is not None
        for r in out.bundle.left_out:
            size = world.files[r.path]["size_bytes"]
            assert r.tokens == bundle.file_cost_estimate(r.path, size)
        assert len(out.bundle.files) + out.bundle.left_out_count == len(plans)
        reply = dumped(out)
        reply.pop("trace_run_id")
        replies.append(reply)
    assert replies[0] == replies[1]


# ---- the exact pass


def test_escaped_lengths_of_the_parts_add_up() -> None:
    lines = ['a "quoted" line', "\ttabbed\\", "non-ASCII \u00e9 \u4e2d \U0001f600", "", "\x01"]
    text = "\n".join(lines)
    assert sum(bundle.escaped_len(x) + 2 for x in lines) - 2 == len(json.dumps(text)) - 2
    f = FilePlan("m.py", "a" * 40, len(text.encode()), len(lines), True, ["1-5 function f(x)"])
    f.units = [Unit("m.py", 1, 5, "f", ("f",))]
    f.text, f.mode, f.bodies = text, "outline", list(f.units)
    b = bundle._block(f, bundle.budget_for(None, mcp=False))
    assert b.text_len == len(json.dumps(bundle.outline_text(f.outline, f.bodies, b.lines))) - 2


def test_fit_rows_keeps_the_longest_run_whose_list_fits() -> None:
    rng = random.Random(3)
    rows = [{"dir": "d\u00e9" * rng.randint(0, 30), "n": rng.randint(0, 10**6)} for _ in range(60)]
    lengths = [bundle.json_lengths(r) for r in rows]
    for tokens, chars in ((0, None), (37, None), (400, 900), (None, 2_000), (10**6, None)):
        n, cost, width = bundle.fit_rows(lengths, tokens=tokens, chars=chars)
        assert (cost, width) == (estimate_json_tokens(rows[:n]), reply_chars(rows[:n]))
        fits = [
            (tokens is None or estimate_json_tokens(rows[:k]) <= tokens)
            and (chars is None or reply_chars(rows[:k]) <= chars)
            for k in range(1, len(rows) + 1)
        ]
        assert n == (fits + [False]).index(False)


def test_an_outline_is_measured_only_when_a_block_needs_it() -> None:
    text, units_ = py_file(["f", "g"])
    files = []
    for i in range(3):
        f = FilePlan(f"m{i}.py", "a" * 40, len(text), text.count("\n"), True)
        f.outline = [f"{s}-{e} function {n}(x)" for n, s, e in units_]
        f.units = [Unit(f.path, s, e, n, (n,)) for n, s, e in units_]
        files.append(f)
    budget = bundle.budget_for(None, mcp=False)
    plan(files, budget, 500, 400)
    for f in files:
        f.text = text
    scope = Scope(prefix="", files=3, tokens=0, expected_output=0, no_mirror=False)
    bundle.fit(files, budget, scope, (500, 2_000), (400, 1_600))
    assert all(f.mode == "full" and "outline_len" not in vars(f) for f in files)


def test_a_300_body_file_over_budget_renders_each_block_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = [f"f{i}" for i in range(300)]
    text, units_ = py_file(names, body=6, width=50)
    f = FilePlan("big.py", "a" * 40, len(text.encode()), text.count("\n"), True)
    f.outline = [f"{s}-{e} function {n}(x)" for n, s, e in units_]
    f.units = [Unit("big.py", s, e, n, (n,), 300 - i) for i, (n, s, e) in enumerate(units_)]
    budget = bundle.budget_for(6_000, mcp=True)
    plan([f], budget, 500, 400)
    f.text = text
    scope = Scope(prefix="", files=1, tokens=0, expected_output=0, no_mirror=False)
    rendered: list[int] = []
    real_render, real_dumps = bundle.outline_text, json.dumps
    dumps = [0]

    def render(*a: Any) -> str:
        rendered.append(1)
        return real_render(*a)

    def count_dumps(*a: Any, **k: Any) -> str:
        dumps[0] += 1
        return real_dumps(*a, **k)

    monkeypatch.setattr(bundle, "outline_text", render)
    monkeypatch.setattr(bundle.json, "dumps", count_dumps)
    fitted = bundle.fit([f], budget, scope, (700, 2_800), (600, 2_400))
    monkeypatch.undo()
    assert rendered == [1]
    # One measure per source line, outline line and unit, and none per demotion.
    assert dumps[0] <= text.count("\n") + 2 * len(units_) + 20
    (row,) = fitted.files
    assert row["mode"] == "outline" and fitted.total <= budget.effective
    assert row["tokens"] == bundle.block_tokens("big.py", row["text"])


def test_plan_and_fit_run_off_the_event_loop(monkeypatch: pytest.MonkeyPatch, env: Env) -> None:
    env.world.add("a.py", "x = 1\n")
    ran: list[str] = []
    real = asyncio.to_thread

    async def spy(fn: Any, *a: Any, **k: Any) -> Any:
        ran.append(fn.__name__)
        return await real(fn, *a, **k)

    monkeypatch.setattr(read_bundle.asyncio, "to_thread", spy)
    env.call(prefix="")
    assert ran == ["_outline_files", "fits_whole", "plan", "fit"]


@pytest.mark.parametrize(("least", "most", "mcp"), [(500, 64_000, False), (500, 20_000, True)])
def test_the_skeleton_costs_the_same_at_every_budget_of_a_transport(
    env: Env, least: int, most: int, mcp: bool
) -> None:
    # What `budgets_with_room` relies on: a budget it names for the reply's own fields
    # costs them as the budget it was named at did.
    def skeletons(token_budget: int) -> list[tuple[int, int]]:
        budget = bundle.budget_for(token_budget, mcp=mcp)
        repo: Any = FakeRepo(env.world)
        scope_build = read_bundle._ScopeBuild(
            repo, "org", "ns", "src/", budget, 250, cfg=None, git_dir=GIT_DIR, cap=1_000
        )
        block = scope_build._bundle_block("src/: a summary")
        counts = CountBlock(total_tokens=9_999, files=12, budget=budget.budget, fits=False)
        return [
            scope_build.skeleton(bundle_block=block),
            scope_build.skeleton(counts=counts),
            scope_build.skeleton(bundle_block=block, counts=counts),
        ]

    assert skeletons(least) == skeletons(most)


# ---- sources


def test_the_degraded_notes_are_costed_in_the_reply(
    monkeypatch: pytest.MonkeyPatch, env: Env
) -> None:
    over_budget_world(env.world)
    env.world.fan_in_error = BackendUnavailableError("caller counts " + "unread " * 30)
    real_as_of = read_bundle.index_as_of

    async def lagging(*a: Any) -> dict[str, Any]:
        for i in range(3):  # notes the request records before the build
            degradations.partial("git_mirror", "lag_unknown", f"{i} " + "x" * 200)
        return await real_as_of(*a)

    monkeypatch.setattr(read_bundle, "index_as_of", lagging)
    for token_budget in range(1_800, 4_200, 61):
        with degradations.scoped() as notes:
            out = env.call(prefix="pkg/", token_budget=token_budget)
        assert sum(isinstance(n, str) for n in notes) == 4
        assert_within(out, bundle.budget_for(token_budget, mcp=False), notes=notes)


def test_a_bundle_every_file_whole_reads_no_fan_in(env: Env) -> None:
    # Fan-in ranks the outlines and bodies of a bundle over its budget only: one every
    # file whole reads none, so a caller read that would fail neither notes it nor keeps
    # it out of the cache. Over budget, the read is made, noted and the bundle not kept.
    for i in range(3):
        text, units = py_file([f"f{i}", f"g{i}"], body=30, width=40)
        env.world.add(f"m{i}.py", text, units=units, fan_in={f"f{i}": 3})
    env.world.fan_in_error = BackendUnavailableError("caller counts unread")
    with degradations.scoped() as notes:
        out = env.call(prefix="")
    assert out.bundle is not None and {f.mode for f in out.bundle.files} == {"full"}
    assert env.world.caller_reads == [] and not [n for n in notes if isinstance(n, str)]
    env.call(prefix="")
    assert env.world.file_reads == 1 and len(env.store.rows) == 1
    with degradations.scoped() as notes:
        out = env.call(prefix="", token_budget=1_500)
    assert out.bundle is not None and "outline" in {f.mode for f in out.bundle.files}
    assert env.world.caller_reads and any("fan_in_unread" in str(n) for n in notes)
    env.call(prefix="", token_budget=1_500)
    assert env.world.file_reads == 3 and len(env.store.rows) == 1


def tabbed_go(names: list[str], *, body: int = 50) -> tuple[str, list[tuple[str, int, int]]]:
    """A Go file of one function per name, each `body` lines indented by four tabs, which
    escape past the estimate's 1.08 (8 bytes a line, 13 characters escaped), and each
    function's (name, start line, end line) for `World.add`."""
    lines: list[str] = []
    units: list[tuple[str, int, int]] = []
    for n in names:
        start = len(lines) + 1
        lines.append(f"func {n}() {{")
        lines.extend(["\t\t\t\tx()"] * body)
        lines.append("}")
        units.append((n, start, len(lines)))
    return "\n".join(lines) + "\n", units


def test_a_whole_estimate_the_exact_pass_demotes_reads_fan_in(env: Env) -> None:
    # The count says the scope fits at 2,500 tokens, and the bundle plans every file whole,
    # but the escaped text runs past the budget. Fan-in is read then: the less-called file
    # is the outline, though it sorts first, and carries its most-called bodies.
    cold = dict(zip([f"a{k}" for k in range(8)], [1, 9, 2, 8, 3, 7, 4, 6], strict=True))
    hot = {f"b{k}": 100 if k == 0 else 1 for k in range(8)}
    for path, fan_in in (("svc/a.go", cold), ("svc/b.go", hot)):
        text, units = tabbed_go(list(fan_in))
        env.world.add(path, text, units=units, fan_in=fan_in, lang="go")
    counts = env.call(prefix="svc/", count_only=True, token_budget=2_500).counts
    assert counts is not None and counts.fits
    out = env.call(prefix="svc/", token_budget=2_500)
    assert out.bundle is not None
    assert_within(out, bundle.budget_for(2_500, mcp=False))
    assert env.world.caller_reads
    files = {f.path: f for f in out.bundle.files}
    assert {p: f.mode for p, f in files.items()} == {"svc/a.go": "outline", "svc/b.go": "full"}
    carried = {
        line.split(" ")[3]: int(line.rsplit("fan-in ", 1)[1].rstrip(")"))
        for line in files["svc/a.go"].text.split("\n")
        if line.startswith("--- body ")
    }
    assert 0 < len(carried) < len(cold)
    assert carried == {name: cold[name] for name in carried}
    assert sorted(carried.values()) == sorted(cold.values())[-len(carried) :]
    said = f"1 full, 1 outline with {len(carried)} bodies by fan-in"
    assert said in out.bundle.summary


def test_without_a_mirror_the_bundle_is_outlines_noted_and_not_kept(env: Env) -> None:
    env.world.mirror = False
    for i in range(3):
        text, units = py_file([f"f{i}"])
        env.world.add(f"m{i}.py", text, units=units)
    with degradations.scoped() as notes:
        out = env.call(prefix="")
    assert out.bundle is not None
    assert {f.mode for f in out.bundle.files} == {"outline"}
    assert "source unread on this server: outlines only" in out.bundle.summary
    assert any("source_unread" in str(n) for n in notes)
    assert env.store.rows == {}
    env.call(prefix="")
    assert env.world.file_reads == 2  # built again, not served from a cache


def test_an_unreadable_blob_makes_its_file_an_outline(env: Env) -> None:
    text, units = py_file(["ok"])
    env.world.add("ok.py", text, units=units)
    text, units = py_file(["gone"])
    env.world.add("gone.py", text, units=units, stored=False)
    raw = b"def bad(x):\n    return '\xff'\n"
    env.world.add("bad.py", raw, units=[("bad", 1, 2)])
    out = env.call(prefix="")
    assert out.bundle is not None
    modes = {f.path: f.mode for f in out.bundle.files}
    assert modes == {"bad.py": "outline", "gone.py": "outline", "ok.py": "full"}
    assert "2 files with unreadable source as outlines" in out.bundle.summary


def test_a_blob_missing_from_the_mirror_is_served_and_not_kept(env: Env) -> None:
    # A mirror that has not fetched the indexed head yet: a later read may find the blob.
    env.world.add("ok.py", "x = 1\n")
    text, units = py_file(["gone"])
    env.world.add("gone.py", text, units=units, stored=False)
    with degradations.scoped() as notes:
        out = env.call(prefix="")
    assert out.bundle is not None
    assert {f.path: f.mode for f in out.bundle.files} == {"gone.py": "outline", "ok.py": "full"}
    assert not [n for n in notes if isinstance(n, str)]  # the summary says it, no note
    assert env.store.rows == {}
    env.call(prefix="")
    assert env.world.file_reads == 2  # built again, not served from a cache


def test_a_build_over_its_budget_answers_500_and_is_not_kept(
    monkeypatch: pytest.MonkeyPatch, env: Env
) -> None:
    # A planner bug: the build is checked before the cache can keep it, so the next call
    # builds again instead of every replica answering 500 from the cache.
    env.world.add("a.py", "x = 1\n")
    real_fit = bundle.fit

    def oversized(*a: Any) -> bundle.Fitted:
        fitted = real_fit(*a)
        row = {"path": "b.py", "blob": "b" * 40, "mode": "full", "tokens": 1, "text": "x" * 80_000}
        return replace(fitted, files=[*fitted.files, row])

    monkeypatch.setattr(bundle, "fit", oversized)
    for _ in range(2):
        with pytest.raises(LoomServerError, match="exceeded its budget"):
            env.call(prefix="")
    assert env.world.file_reads == 2 and env.store.rows == {}


def test_a_blob_that_is_not_utf8_is_kept(env: Env) -> None:
    # Its id addresses its content: every read finds the same bytes.
    env.world.add("ok.py", "x = 1\n")
    env.world.add("bad.py", b"def bad(x):\n    return '\xff'\n", units=[("bad", 1, 2)])
    out = env.call(prefix="")
    assert out.bundle is not None
    assert {f.path: f.mode for f in out.bundle.files} == {"bad.py": "outline", "ok.py": "full"}
    assert len(env.store.rows) == 1
    env.call(prefix="")
    assert env.world.file_reads == 1


def test_a_file_without_source_or_outline_is_left_out_as_unreadable(env: Env) -> None:
    env.world.add("ok.py", "x = 1\n")
    env.world.add("a/run.ipynb", '{"cells": []}\n')  # a notebook is never read whole
    out = env.call(prefix="")
    assert out.bundle is not None
    assert [f.path for f in out.bundle.files] == ["ok.py"]
    assert [(r.path, r.reason) for r in out.bundle.left_out] == [("a/run.ipynb", "unreadable")]
    # Nothing a later read serves: neither the notebook nor its directory is named.
    assert "code.read path=" not in out.bundle.summary
    assert "prefix=" not in out.bundle.summary
    counts = env.call(prefix="", count_only=True).counts
    assert counts is not None and counts.fits is False


def test_a_file_past_the_read_cap_is_an_outline_and_the_rest_are_read(
    monkeypatch: pytest.MonkeyPatch, env: Env
) -> None:
    # The cap lowered after indexing: `big.py` still has chunks, and the most callers,
    # so a plan that read it would ask for it first and the read would end there.
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 2_000)
    text, units = py_file(["hot"], body=60, width=40)
    big = env.world.add("big.py", text, units=units, fan_in={"hot": 50})
    small = {}
    for name in ("a", "b"):
        text, units = py_file([name])
        small[f"{name}.py"] = text
        env.world.add(f"{name}.py", text, units=units)
    out = env.call(prefix="")
    assert out.bundle is not None
    files = {f.path: f for f in out.bundle.files}
    assert files["big.py"].mode == "outline"
    assert {p: files[p].text for p in small} == small
    assert all(big not in oids for oids in env.world.blob_reads)
    assert "unreadable source" not in out.bundle.summary


def test_files_past_what_one_request_reads_keep_their_outlines(
    monkeypatch: pytest.MonkeyPatch, env: Env
) -> None:
    # Every file fits whole by the estimate, but one request reads only as many bytes as
    # `a.py` and `b.py` hold: they are read whole, and every file after them in plan order
    # keeps its outline without bodies, or without one is left out for the budget.
    texts = {}
    for name in ("a", "b", "c"):
        text, units = py_file([name])
        texts[f"{name}.py"] = text
        env.world.add(f"{name}.py", text, units=units)
    env.world.add("d.py", "x = 1\n")
    read = [env.world.files[p]["blob_sha"] for p in ("a.py", "b.py")]
    cut = sum(len(env.world.blobs[b]) for b in read)
    monkeypatch.setattr(gitrepo, "SOURCE_BYTES_PER_REQUEST", cut)
    out = env.call(prefix="")
    assert out.bundle is not None
    files = {f.path: f for f in out.bundle.files}
    assert {p: (files[p].mode, files[p].text) for p in ("a.py", "b.py")} == {
        p: ("full", texts[p]) for p in ("a.py", "b.py")
    }
    assert files["c.py"].mode == "outline" and "--- body" not in files["c.py"].text
    assert [r.model_dump() for r in out.bundle.left_out] == [
        {"path": "d.py", "tokens": bundle.file_cost_estimate("d.py", 6), "reason": "budget"}
    ]
    assert env.world.blob_reads == [read]
    summary = out.bundle.summary
    assert "2 full, 1 outline with 0 bodies by fan-in; 1 left out" in summary
    assert 'code.read path="c.py"' in summary


def test_a_git_failure_turns_planned_files_into_outlines_noted_and_not_kept(
    monkeypatch: pytest.MonkeyPatch, env: Env
) -> None:
    for i in range(3):
        text, units = py_file([f"f{i}"])
        env.world.add(f"m{i}.py", text, units=units)

    async def timed_out(*_a: Any, **_k: Any) -> dict[str, bytes | None]:
        raise gitrepo.GitTimedOut("git cat-file timed out")

    monkeypatch.setattr(gitrepo, "read_blobs", timed_out)
    with degradations.scoped() as notes:
        out = env.call(prefix="")
    assert out.bundle is not None
    assert {f.mode for f in out.bundle.files} == {"outline"}
    assert "3 files with unreadable source as outlines" in out.bundle.summary
    assert "git_mirror: source_unread (GitTimedOut)" in notes
    assert_within(out, bundle.budget_for(None, mcp=False), notes=notes)
    assert env.store.rows == {}


def test_an_unread_file_left_out_is_not_counted_as_an_outline(env: Env) -> None:
    env.world.add("ok.py", "x = 1\n")
    env.world.add("gone.txt", "no declarations\n", stored=False)
    out = env.call(prefix="")
    assert out.bundle is not None
    assert [(r.path, r.reason) for r in out.bundle.left_out] == [("gone.txt", "unreadable")]
    assert "unreadable source" not in out.bundle.summary


# ---- scope bounds


def test_past_2000_files_the_reply_is_counts_and_an_empty_bundle(
    monkeypatch: pytest.MonkeyPatch, env: Env
) -> None:
    for i in range(2_001):
        env.world.add(f"big/d{i % 5}/f{i}.py", "x = 1\n", chunks=1)
    out = env.call(prefix="big/")
    assert out.bundle is not None and out.bundle.files == []
    assert out.bundle.summary.startswith("2,001 files under big/ (over 2,000)")
    assert out.counts is not None and out.counts.files == 2_001
    assert {c.dir for c in out.counts.children} == {f"big/d{i}/" for i in range(5)}
    assert env.world.blob_reads == []
    assert bundle.reply_tokens(dumped(out)) <= out.bundle.total_tokens <= 16_000
    (trace,) = env.traces  # no file carried: the row abstains in both columns
    assert trace["abstain"] is True and trace["retrieval_risk"] == "abstain"


def test_past_2000_files_the_total_stays_within_the_budget(env: Env) -> None:
    # The children are costed inside the counts block, whose estimate floors the sum of
    # the block and the rows, so they fit a token less than the block leaves.
    for i in range(2_001):
        env.world.add(f"big/d{i % 250}/f{i}.py", "x = 1\n")
    for token_budget in range(500, 700, 3):
        out = env.call(mcp=True, prefix="big/", token_budget=token_budget)
        assert out.bundle is not None and out.counts is not None
        effective = bundle.budget_for(token_budget, mcp=True).effective
        assert bundle.reply_tokens(dumped(out)) <= out.bundle.total_tokens <= effective


def test_past_2000_files_too_small_a_budget_names_the_budgets_that_fit(env: Env) -> None:
    root = "q" * 600 + "/"
    for i in range(2_001):
        env.world.add(f"{root}d{i % 3}/f{i}.py", "x = 1\n")
    with pytest.raises(ValidationError) as e:
        env.call(mcp=True, prefix=root, token_budget=500)
    sent = sent_budgets(e.value)
    assert sent is not None and sent[1] == bundle.MCP_MAX
    out = env.call(mcp=True, prefix=root, token_budget=sent[0])
    assert out.bundle is not None and out.counts is not None and out.bundle.files == []
    reply = dumped(out)
    assert bundle.reply_tokens(reply) <= out.bundle.total_tokens
    assert out.bundle.total_tokens <= bundle.budget_for(sent[0], mcp=True).effective
    with pytest.raises(ValidationError):
        env.call(mcp=True, prefix=root, token_budget=sent[0] - 1)


def test_reference_files_are_counted_and_left_out(env: Env) -> None:
    env.world.add("t/a.py", "x = 1\n")
    env.world.add("t/expected.out", "out\n", lang=REFERENCE_LANG)
    out = env.call(prefix="t/")
    assert out.bundle is not None
    assert [f.path for f in out.bundle.files] == ["t/a.py"]
    assert "1 expected-output file not included" in out.bundle.summary


def test_an_empty_scope_is_not_found(env: Env) -> None:
    env.world.add("a.py", "x = 1\n")
    with pytest.raises(NotFoundError, match="code.files path_prefix=nope/"):
        env.call(prefix="nope/")


def test_too_small_a_budget_names_the_budgets_that_fit(env: Env) -> None:
    for i in range(50):
        env.world.add(f"p/{'n' * 300}{i}.py", "x = 1\n" * 50)
    with pytest.raises(ValidationError) as e:
        env.call(prefix="p/", token_budget=500)
    sent = sent_budgets(e.value)
    assert sent is not None and sent[1] == bundle.HTTP_MAX
    out = env.call(prefix="p/", token_budget=sent[0])
    assert_within(out, bundle.budget_for(sent[0], mcp=False))
    with pytest.raises(ValidationError):
        env.call(prefix="p/", token_budget=sent[0] - 1)


def test_a_refused_bundle_reads_no_declarations(env: Env) -> None:
    # The refusal needs the file rows alone, and is never cached: a retry at too small a
    # budget reads them again and nothing more.
    text, units = py_file(["f", "g"])
    for i in range(50):
        env.world.add(f"p/{'n' * 300}{i}.py", text, units=units)
    for _ in range(2):
        with pytest.raises(ValidationError):
            env.call(prefix="p/", token_budget=500)
    assert env.world.file_reads == 2 and env.world.outline_rows == 0


@pytest.mark.parametrize(
    ("root", "lengths", "outcomes"),
    [
        # Past about 13,000 characters the summary bound, which costs the longest path
        # three times, leaves MCP's largest budget no room in its tokens.
        ("p/", range(12_000, 15_001, 500), {"from", "none"}),
        # The prefix, in the summary once, escapes to 6,000 characters (\u00e9 each) and
        # costs 250 tokens: the characters run out first, and since the left-out rows'
        # room grows with the budget, the budgets served can stop short of the largest.
        ("\u00e9" * 1_000 + "/", range(5_800, 6_301, 100), {"from", "capped", "none"}),
    ],
)
def test_over_mcp_a_refusal_names_only_budgets_that_are_served(
    monkeypatch: pytest.MonkeyPatch, root: str, lengths: range, outcomes: set[str]
) -> None:
    # A path a crafted repository can hold: git bounds no path's length.
    seen = set()
    for length in lengths:
        world = World()
        world.add(f"{root}{'n' * length}.py", "x = 1\n")
        env = install(monkeypatch, world)
        sent: set[tuple[int, int] | None] = set()
        for token_budget in (bundle.MIN_BUDGET, bundle.MCP_MAX):
            try:
                out = env.call(mcp=True, prefix=root, token_budget=token_budget)
            except ValidationError as e:
                sent.add(sent_budgets(e))
                continue
            assert_within(out, bundle.budget_for(token_budget, mcp=True))
        for named in sent:
            if named is None:  # no budget is served: the largest is refused too
                seen.add("none")
                with pytest.raises(ValidationError, match="read a narrower prefix"):
                    env.call(mcp=True, prefix=root, token_budget=bundle.MCP_MAX)
                continue
            least, most = named
            seen.add("capped" if most < bundle.MCP_MAX else "from")
            for token_budget in (least, most):
                out = env.call(mcp=True, prefix=root, token_budget=token_budget)
                assert_within(out, bundle.budget_for(token_budget, mcp=True))
            for token_budget in (least - 1, most + 1):
                if bundle.MIN_BUDGET <= token_budget <= bundle.MCP_MAX:
                    with pytest.raises(ValidationError):
                        env.call(mcp=True, prefix=root, token_budget=token_budget)
    assert seen == outcomes


def test_outline_rows_are_read_up_to_what_the_budget_could_carry(env: Env) -> None:
    for i in range(12):  # 1,200 declarations, past a 1,000-token budget's 726 rows
        text, units = py_file([f"f{k}" for k in range(100)], body=1, width=1)
        env.world.add(f"m{i:02}.py", text, units=units)
    budget = bundle.budget_for(1_000, mcp=False)
    cap = bundle.outline_rows_max(budget)
    out = env.call(prefix="", token_budget=1_000)
    assert env.world.outline_rows == cap == 726
    assert out.bundle is not None
    assert "outline rows capped at m07.py, later files have none" in out.bundle.summary
    assert all(f.path <= "m07.py" for f in out.bundle.files)
    assert_within(out, budget)


def test_no_outline_line_is_shorter_than_the_row_bound_assumes() -> None:
    for kind in OUTLINE_DEFAULT_KINDS:
        entry = {"start_line": 1, "end_line": 1, "kind": kind, "qualified_name": "x"}
        line = bundle.outline_line(entry)
        assert bundle.escaped_len(line) + 2 >= bundle.OUTLINE_LINE_MIN_CHARS, kind
    # A 64,000-token reply carries at most 23,272 such lines at 4 characters a token.
    assert bundle.outline_rows_max(bundle.budget_for(64_000, mcp=False)) == 2 * 23_272
    assert bundle.outline_rows_max(bundle.budget_for(None, mcp=True)) == 2 * 4_363


# ---- requests


@pytest.mark.parametrize(
    ("prefix", "normal"),
    [
        ("", ""),
        (".", ""),
        ("./", ""),
        ("/src/", "src/"),
        ("./src/", "src/"),
        ("./src/app", "src/app"),
        ("src\\app", "src/app"),
        ("  src/  ", "src/"),
        ("././/src", "src"),
        ("/./src", "src"),
    ],
)
def test_one_prefix_names_the_same_scope_in_code_read_and_code_diagram(
    prefix: str, normal: str
) -> None:
    drawn = normalized_args(CodeDiagramInput(kind="module", prefix=prefix), "org", "ns")
    assert read_bundle.normalize_prefix(prefix) == drawn["prefix"] == normal


@pytest.mark.parametrize("prefix", ["../x", "src/../../x", "src//x", "a\0b", "/../x"])
def test_a_prefix_outside_the_repository_is_refused(prefix: str) -> None:
    with pytest.raises(ValidationError, match="repository-relative"):
        read_bundle.normalize_prefix(prefix)
    with pytest.raises(ValidationError, match="repository-relative"):
        normalized_args(CodeDiagramInput(kind="module", prefix=prefix), "org", "ns")


# ---- cache


def test_a_second_read_at_the_same_stamp_is_a_hit_and_a_new_stamp_a_miss(env: Env) -> None:
    env.world.add("a.py", "x = 1\n")
    first = env.call(prefix="")
    second = env.call(prefix="")
    assert env.world.file_reads == 1
    assert second.bundle == first.bundle and env.traces[-1]["args"]["cached"] is True
    read_bundle._BUNDLE_L1.clear()
    env.call(prefix="")
    assert env.world.file_reads == 1  # the stored row answers another replica
    env.world.updated_at = "2"  # a compiler tier or name-table repair at the same commit
    env.call(prefix="")
    assert env.world.file_reads == 2


def test_the_budget_shape_is_part_of_the_key(env: Env) -> None:
    env.world.add("a.py", "x = 1\n")
    env.call(prefix="")
    env.call(prefix="", token_budget=8_000)
    env.call(mcp=True, prefix="")
    assert env.world.file_reads == 3


def test_the_read_cap_is_part_of_the_key(monkeypatch: pytest.MonkeyPatch, env: Env) -> None:
    # The cap sets which files a bundle reads, and so whether a count fits: a cap lowered
    # since a bundle and a count were stored answers with neither.
    text, units = py_file(["f"], body=60, width=40)
    env.world.add("a.py", text, units=units)
    before = env.call(prefix=""), env.call(prefix="", count_only=True)
    monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 1_000)
    after = env.call(prefix=""), env.call(prefix="", count_only=True)
    assert [b.bundle.files[0].mode for b, _ in (before, after) if b.bundle] == ["full", "outline"]
    assert [c.counts.fits for _, c in (before, after) if c.counts] == [True, False]
    assert env.world.file_reads == 2


def test_the_indexed_prefixes_are_part_of_the_key(
    monkeypatch: pytest.MonkeyPatch, env: Env
) -> None:
    # The entry's prefixes set which files the scope holds: prefixes narrowed since a
    # bundle and a count were stored answer with neither.
    entry = SimpleNamespace(path_prefixes=())
    monkeypatch.setattr(read_bundle, "repo_for_namespace", lambda *_: entry)
    env.world.add("src/a.py", "x = 1\n")
    env.world.add("vendor/c.py", "z = 3\n")
    before = env.call(prefix=""), env.call(prefix="", count_only=True)
    entry.path_prefixes = ("src/",)
    after = env.call(prefix=""), env.call(prefix="", count_only=True)
    assert [[f.path for f in b.bundle.files] for b, _ in (before, after) if b.bundle] == [
        ["src/a.py", "vendor/c.py"],
        ["src/a.py"],
    ]
    assert [c.counts.files for _, c in (before, after) if c.counts] == [2, 1]
    assert env.world.indexed == [(), (), ("src/",), ("src/",)]


def test_only_a_request_that_waits_on_a_build_takes_its_latency_budget(env: Env) -> None:
    env.world.add("a.py", "x = 1\n")

    async def shape(**args: Any) -> str:
        await env.acall(prefix="", **args)
        return current_budget_shape()

    async def together() -> list[str]:  # the second request joins the first one's build
        return await asyncio.gather(*(asyncio.create_task(shape()) for _ in range(2)))

    assert asyncio.run(together()) == ["prefix_bundle"] * 2
    assert env.world.file_reads == 1
    assert [t["args"]["cached"] for t in env.traces] == [False, False]
    assert asyncio.run(shape()) == ""  # served from the cache: the base budget
    assert env.traces[-1]["args"]["cached"] is True
    assert asyncio.run(shape(count_only=True)) == "prefix_count"


def test_seeded_random_scopes_hold_over_mcp(monkeypatch: pytest.MonkeyPatch) -> None:
    rng = random.Random(7)
    for _ in range(5):
        world = World()
        for i in range(rng.randint(20, 120)):
            names = [f"f{i}_{k}" for k in range(rng.randint(0, 5))]
            text, units = py_file(
                names or ["only"], body=rng.randint(1, 40), width=rng.randint(5, 80)
            )
            world.add(
                f"r/{rng.choice('abc')}/m{i}.py",
                text,
                units=units if names else [],
                fan_in={n: rng.randint(0, 9) for n in names},
            )
        env = install(monkeypatch, world)
        token_budget = rng.choice([3_000, 8_000, 20_000])
        out = env.call(mcp=True, prefix="r/", token_budget=token_budget)
        assert_within(out, bundle.budget_for(token_budget, mcp=True))
        assert out.bundle is not None
        assert math.isclose(out.bundle.fill, 0.85)
