"""`code.read` with `prefix` and `count_only`: the scope's estimated tokens per child
directory, costed as a bundle costs a whole file, and whether it fits whole."""

from __future__ import annotations

import itertools
import math
import re
from pathlib import PurePosixPath
from typing import Any

import pytest

from server.code.domain import bundle, units
from server.code.domain.extract.lang_reference import REFERENCE_LANG
from server.code.domain.units import CHARS_PER_TOKEN, rate_table
from server.core.errors import ValidationError
from server.observability import degradations
from server.settings import settings
from tests.unit.code_bundle_fakes import HEAD, Env, World, install, py_file

NAMES = [
    "a.py",
    "A.PY",
    "Makefile",
    ".bashrc",
    ".env.local",
    "archive.tar.gz",
    "file.",
    "...",
    "..a",
    "a..b",
    "x.YAML",
    "y.yml",
    "q.sql",
    "run.sh",
    "notes.md",
    "data.json",
    "lib.rs",
    "main.go",
    "weird.p y",
    "ünïcode.py",
    "名前.ts",
    "trailing.dots..",
    "no_ext",
    "dir.d/file",
    "dir.d/file.py",
    ".hidden/.x",
    ".hidden/x.sql",
    "a/b/c/d.e.f.sh",
    "tab\t.py",
    "new\nline.md",
]


def test_the_rate_table_is_the_extension_map() -> None:
    exts, rates = rate_table()
    assert exts == sorted(units._KIND_BY_EXT)
    assert dict(zip(exts, rates, strict=True)) == {
        ext: CHARS_PER_TOKEN[kind] for ext, kind in units._KIND_BY_EXT.items()
    }


@pytest.mark.parametrize("name", NAMES)
def test_the_extension_pattern_reads_what_kind_of_path_reads(name: str) -> None:
    for path in (name, f"src/pkg/{name}"):
        found = re.search(bundle.EXT_RE, path)
        assert (found.group(1) if found else "") == PurePosixPath(path).suffix.lstrip(".")


def _sql_cost(path: str, size_bytes: int) -> int:
    """`prefix_token_counts`'s per-file formula, step by step, with its parameters."""
    exts, rates = rate_table()
    found = re.search(bundle.EXT_RE, path)
    ext = (found.group(1) if found else "").lower()
    rate = dict(zip(exts, rates, strict=True)).get(ext, CHARS_PER_TOKEN["default"])
    return math.ceil(size_bytes * bundle.ESCAPE / rate) + (len(path) + bundle.HEADER_CHARS) // 4 + 1


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("size", [0, 1, 37, 4_096, 1_000_003])
def test_a_files_estimate_is_the_statements_formula(name: str, size: int) -> None:
    path = f"src/{name}"
    assert bundle.file_cost_estimate(path, size) == _sql_cost(path, size)


def _scope(
    world: World, children: int, files_each: int, size: int, root: str = "s/", *, top: bool = True
) -> None:
    for c in range(children):
        for i in range(files_each):
            world.add(f"{root}c{c:03}/f{i}.py", "x" * (size - 1) + "\n")
    if top:
        world.add(f"{root}top.py", "x = 1\n")
    world.add(f"{root}expected.txt", "out\n", lang=REFERENCE_LANG)


def test_counts_sum_the_scope_by_child(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _scope(world, 3, 4, 500)
    env = install(monkeypatch, world)
    out = env.call(prefix="s/", count_only=True)
    assert out.bundle is None and out.counts is not None
    counts = out.counts
    assert counts.files == 13
    each = bundle.file_cost_estimate("s/c000/f0.py", 500)
    top = bundle.file_cost_estimate("s/top.py", 6)
    assert counts.total_tokens == 12 * each + top
    assert [(c.dir, c.files) for c in counts.children] == [
        ("s/c000/", 4),
        ("s/c001/", 4),
        ("s/c002/", 4),
        ("s/", 1),
    ]
    assert counts.children_more == 0 and counts.budget == 16_000 and counts.fits
    assert out.as_of == {"commit": HEAD, "branch": "main", "status": "fresh"}
    assert env.traces[-1]["route"] == "prefix_count"


def test_children_past_the_reply_are_counted_in_children_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = World()
    for c in range(250):
        world.add(f"r/{'d' * 180}{c:03}/f.py", "x = 1\n")
    env = install(monkeypatch, world)
    out = env.call(mcp=True, prefix="r/", count_only=True)
    assert out.counts is not None
    shown = len(out.counts.children)
    assert shown <= bundle.CHILDREN_MAX
    assert out.counts.children_more == 250 - shown > 0


def test_fits_says_whether_the_bundle_is_every_file_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for size, fits in ((2_000, True), (9_000, False)):
        world = World()
        _scope(world, 2, 3, size)
        env = install(monkeypatch, world)
        counts = env.call(prefix="s/", count_only=True, token_budget=12_000).counts
        assert counts is not None and counts.fits is fits
        out = env.call(prefix="s/", token_budget=12_000)
        assert out.bundle is not None
        whole = all(f.mode == "full" for f in out.bundle.files) and not out.bundle.left_out_count
        assert whole is fits


def test_a_count_is_cached_apart_from_the_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    _scope(world, 1, 1, 100)
    env = install(monkeypatch, world)
    env.call(prefix="s/", count_only=True)
    env.call(prefix="s/", count_only=True)
    assert env.traces[-1]["args"]["cached"] is True
    out = env.call(prefix="s/")
    assert out.bundle is not None and out.counts is None


def _outcome(env: Env, **args: Any) -> str:
    """What a bundle answers: every file whole, not, or a refusal of its budget."""
    try:
        out = env.call(**args)
    except ValidationError:
        return "refused"
    assert out.bundle is not None
    whole = all(f.mode == "full" for f in out.bundle.files) and not out.bundle.left_out_count
    return "whole" if whole else "partial"


BOTH = {"whole", "partial"}
OUTLINES = {"partial"}  # without a mirror, never whole
REFUSED = {"refused"}


@pytest.mark.parametrize("mirror", [True, False])
@pytest.mark.parametrize("mcp", [False, True])
@pytest.mark.parametrize(
    ("root", "token_budget", "layout", "sizes", "outcomes"),
    [
        # `outcomes`: what the bundle answers without a mirror and with one, each over
        # HTTP and over MCP.
        ("s/", 4_000, (2, 3, True), range(1_200, 2_400, 23), ((OUTLINES,) * 2, (BOTH,) * 2)),
        # A summary of every file whole longer than SUMMARY_PLAN_CHARS: the reserve both
        # sides take grows with it. A step of 3 bytes is under a token a file.
        (
            "p" * 497 + "/",
            4_000,
            (2, 3, True),
            range(400, 1_900, 3),
            ((OUTLINES,) * 2, (BOTH,) * 2),
        ),
        # The least budget and one file, the bundle's own fields costed at their widest:
        # beside a 251-character path they leave no room, so the bundle is refused and the
        # count does not fit; beside a 51-character one the file fits over HTTP until it
        # outgrows the budget.
        ("q" * 240 + "/", 500, (1, 1, False), range(1, 700, 7), ((REFUSED,) * 2, (REFUSED,) * 2)),
        (
            "q" * 40 + "/",
            500,
            (1, 1, False),
            range(1, 700, 7),
            ((OUTLINES, REFUSED), (BOTH, REFUSED)),
        ),
        # The note a bundle without a mirror carries leaves no room beside a 75-character
        # path over HTTP at 500, nor beside a 12-character one over MCP at 510, where a
        # mirror's bundle has room.
        ("q" * 64 + "/", 500, (1, 1, False), range(1, 700, 7), ((REFUSED,) * 2, (BOTH, REFUSED))),
        ("q/", 510, (1, 1, False), range(1, 700, 7), ((OUTLINES, REFUSED), (BOTH, BOTH))),
    ],
)
def test_fits_agrees_with_the_bundle_at_the_edge(
    monkeypatch: pytest.MonkeyPatch,
    mirror: bool,
    mcp: bool,
    root: str,
    token_budget: int,
    layout: tuple[int, int, bool],
    sizes: range,
    outcomes: tuple[tuple[set[str], set[str]], tuple[set[str], set[str]]],
) -> None:
    # The files are lines of ASCII "x", which escape within the estimate's 1.08.
    seen = set()
    for size in sizes:
        world = World(mirror=mirror)
        children, files_each, top = layout
        _scope(world, children, files_each, size, root, top=top)
        env = install(monkeypatch, world)
        args = {"mcp": mcp, "prefix": root, "token_budget": token_budget}
        counts = env.call(**args, count_only=True).counts
        assert counts is not None
        outcome = _outcome(env, **args)
        if mirror:
            assert (outcome == "whole") is counts.fits, size
        else:  # outlines only: `fits` is still the estimate, false where a bundle is refused
            assert outcome != "refused" or not counts.fits, size
        seen.add(outcome)
    assert seen == outcomes[mirror][mcp]


def test_a_count_answers_for_the_mirror_of_the_server_that_reads_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Replicas share the cache table, and only one without a mirror costs the note its
    # bundle carries: at 500 tokens it leaves no room beside this path.
    root = "q" * 64 + "/"
    world = World()
    _scope(world, 1, 1, 50, root, top=False)
    env = install(monkeypatch, world)
    args = {"prefix": root, "token_budget": 500}
    counts = env.call(**args, count_only=True).counts
    assert counts is not None and counts.fits
    world.mirror = False
    for _ in range(2):  # not kept: the note names the mirror's state, which a clone changes
        with degradations.scoped() as notes:
            counts = env.call(**args, count_only=True).counts
        assert counts is not None and not counts.fits
        assert env.traces[-1]["args"]["cached"] is False
        assert not [n for n in notes if isinstance(n, str)]  # the count carries no note
    assert _outcome(env, **args) == "refused"
    world.mirror = True
    env.call(**args, count_only=True)
    assert env.traces[-1]["args"]["cached"] is True


@pytest.mark.parametrize("mcp", [False, True])
def test_fits_agrees_with_the_bundle_beside_files_without_chunks(
    monkeypatch: pytest.MonkeyPatch, mcp: bool
) -> None:
    # An empty `__init__.py` and an `x = 1` module (one declaration) have no chunks and
    # are read whole as any other file.
    seen = set()
    for size in range(1_000, 2_400, 23):
        world = World()
        _scope(world, 2, 3, size)
        world.add("s/__init__.py", "", chunks=0)
        world.add("s/c000/const.py", "x = 1\n", chunks=0, declarations=1)
        env = install(monkeypatch, world)
        args = {"mcp": mcp, "prefix": "s/", "token_budget": 4_000}
        counts = env.call(**args, count_only=True).counts
        assert counts is not None
        outcome = _outcome(env, **args)
        assert (outcome == "whole") is counts.fits, size
        seen.add(outcome)
    assert seen == BOTH


@pytest.mark.parametrize(
    "unreadable", ["notebook", "past_the_cap", "without_a_blob", "declared_only"]
)
def test_a_file_no_bundle_reads_whole_never_fits(
    monkeypatch: pytest.MonkeyPatch, unreadable: str
) -> None:
    world = World()
    _scope(world, 1, 2, 300)
    if unreadable == "notebook":
        world.add("s/c000/Run.IPYNB", '{"cells": []}\n')
    elif unreadable == "past_the_cap":  # the cap lowered after the file was indexed
        monkeypatch.setattr(settings, "code_ingest_max_file_bytes", 1_000)
        world.add("s/c000/big.py", "x" * 1_500 + "\n")
    elif unreadable == "without_a_blob":  # a row written before blob ids were recorded
        world.add("s/c000/old.py", "x = 1\n")
        world.files["s/c000/old.py"]["blob_sha"] = ""
    else:  # a generated file the index declares without its text
        text, units_ = py_file(["a", "b"])
        world.add("s/c000/types_pb2.py", text, units=units_, chunks=0)
    env = install(monkeypatch, world)
    counts = env.call(prefix="s/", count_only=True).counts
    assert counts is not None and counts.fits is False
    assert counts.total_tokens < 4_000  # every file whole would fit the default budget
    assert _outcome(env, prefix="s/") == "partial"


def test_a_scope_past_2000_files_never_fits(monkeypatch: pytest.MonkeyPatch) -> None:
    world = World()
    # Empty files with three-character names: 31 tokens each, 2,001 within 64,000.
    alphabet = "abcdefghijklmnopqrstuvwxyz0123456789"
    for a, b, c in itertools.islice(itertools.product(alphabet, repeat=3), 2_001):
        world.add(f"{a}{b}{c}", "")
    env = install(monkeypatch, world)
    counts = env.call(prefix="", count_only=True, token_budget=64_000).counts
    assert counts is not None and counts.files == 2_001
    assert counts.total_tokens < 63_000 and counts.fits is False
    out = env.call(prefix="", token_budget=64_000)
    assert out.bundle is not None and out.bundle.files == []
