"""Pure helpers for code.test_gate: the pre-PR obligation list.

A change carries two obligations before "done": the tests linked to it must run, and the
parts of it a coverage run measured unexecuted must be named (so the author writes a test,
or says why not). This module turns the raw evidence into test rows ordered by the
STRENGTH of their evidence, each saying why it is there and how to run it, and sorts the
touched definitions into `untested` (measured unexecuted) and `unlinked` (no coverage run
and no static link).

Why evidence order: a test file that is itself in the diff is an obligation on its own
evidence (you edited it, run it); a coverage run measured its tests executing the
definition; the one test file named after an edited module (`test_foo.py` for `foo.py`)
is where the repository itself keeps the module's tests; a static call chain names a test
that reaches the definition; a stem partner among the test map's rows holds an edited
file's stem in its name; a test-map row is mined history about the file; a file neighbour
is a test that calls other definitions of the edited file and says nothing about this
one, so neighbours only fill a short list. A test file is listed once, under its
strongest kind, so a kind about the definition comes before a kind about the file: the
row then names the test and the definition it links to, and a row named after an edited
module says so in `named_for` whatever its kind.

A call-chain row whose file holds no test that uses a touched definition itself (a test that
uses one only through a helper, a chain of two or more calls, a call of the function a
touched nested function is defined in, an override or a subclass), a test-map row and a
neighbour are leads, not links: a base class every test reaches through its subclasses, a
test double, a suite that calls every function of a directory, a file half the suite calls
into. The file named after an edited module is never one. A test file (`is_test_path`: a
test directory or a test-named file) is read as a test, except a definition other tests call
or take as a fixture: such a helper (a `conftest.py` fixture, a builder) is support, and a
file whose only use of the change is a helper is a lead (`use_nodes`). No path tells a
helper from a test, so a helper whose callers the walk does not read (at its last hop, or
past a hop's row limit) reads as a test, and a test another test calls as a helper. A row
that is neither a lead nor a stem partner, or that is the named file, says `must_run`: those
rows come first and are the tests to run first. At most `SHORT_LIST` leads are named, the
strongest first, beside every row of another kind, and `tests_unnamed` counts the rest.
Test-map rows are ranked by what ties the test to the edited file (`_map_class`): a
co-change, then a name, then a coverage run alone, so a suite every function's file maps to
falls behind the tests that name the file. The cut never falls between neighbours the order
cannot tell apart: seven files that each call one definition of the file name none. A chain
links a test to a touched definition, so chains of one strength are cut by path: a change a
chain links a test to always names one.

A static graph cannot prove that no test runs a definition: tests reach code through
fixtures, string dispatch and public entry points the graph holds no edge for. So only a
coverage run says `untested`, and a file-level row never clears `unlinked`.

Run commands: a row carries a runnable `run` when the harness is derivable
from the path, else `run_unknown=True` — never a guessed suite command.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from functools import partial
from pathlib import PurePosixPath
from typing import Any

# Evidence kinds, strongest first. The integer is the sort key and the name rides the wire
# as `why`; keep the order stable — the plugin renders it.
CHANGED_TEST = "changed_test"
COVERAGE = "coverage"
STATIC_CALL = "static_call"
STEM_PARTNER = "stem_partner"
TEST_MAP = "test_map"
FILE_NEIGHBOR = "file_neighbor"
_ORDER = {
    CHANGED_TEST: 0,
    COVERAGE: 1,
    STATIC_CALL: 2,
    STEM_PARTNER: 3,
    TEST_MAP: 4,
    FILE_NEIGHBOR: 5,
}
# What the index knows of one definition's tests, as `code.edit_context` reports it.
EXECUTED = "executed"
UNEXECUTED = "unexecuted"
LINKED = "linked"
UNLINKED = "unlinked"
# The order of a row named after an edited module (`named_for`) that is neither a changed
# test nor a measured one: ahead of every other row the index derives.
_NAMED_ORDER = _ORDER[COVERAGE] + 0.5
# A short list. File neighbours are added only while the list is shorter than this: they
# say nothing about the touched definitions, so they are a lead when little else is known
# and never take a row's place. At most this many leads are named, beside every row of
# another kind.
SHORT_LIST = 4
# Definitions a row names in `links_to`.
_LINKS_SHOWN = 10

_TEST_DIR_RE = re.compile(r"(^|/)(tests?|__tests__|spec|specs)(/|$)")
_TEST_FILE_RE = re.compile(
    r"(^|/)(test_[^/]+\.(py|sh|sql|rb|go)|[^/]+_test\.(py|go|rs|cc|cpp|c|ts|js|tsx|jsx)"
    r"|[^/]+\.(test|spec)\.(ts|js|tsx|jsx|mjs|cjs)|[^/]*Tests?\.(java|kt|cs|swift|php)"
    r"|[^/]*(Tests?|Spec|Suite|IT)\.scala"  # ScalaTest's `FolioSpec`, MUnit's `FolioSuite`
    r"|gtest_[^/]+\.(cpp|cc)|[^/]+-test\.(cpp|cc))$"  # `-test.cpp`
)
TEST_PATH_PATTERN = f"(?:{_TEST_DIR_RE.pattern}|{_TEST_FILE_RE.pattern})"


def is_test_path(path: str) -> bool:
    """A path the repository's conventions mark as a test: a test directory such as
    tests/, test/ or spec/, or a test-named file. Fixture and data files under tests/
    count too — a changed fixture is still something to re-run against."""
    p = (path or "").strip().lstrip("./")
    return bool(p) and (bool(_TEST_DIR_RE.search(p)) or is_test_named(p))


def is_test_named(path: str) -> bool:
    """A file whose own name marks it a test (test_x.py, x_test.go, XTest.java,
    gtest_x.cpp), as against a fixture that is a test path only by its directory."""
    return bool(_TEST_FILE_RE.search((path or "").strip().lstrip("./")))


def _stem(path: str) -> str:
    name = PurePosixPath(path).stem.lower()
    # 02345_foo_bar.sql -> foo_bar; test_foo -> foo; foo_test -> foo
    name = re.sub(r"^\d+_", "", name)
    name = re.sub(r"^test_?", "", name)
    name = re.sub(r"_?tests?$", "", name)
    name = re.sub(r"\.(test|spec)$", "", name)
    return name


def stem_partners(test_path: str, src_paths: list[str]) -> list[str]:
    """Source files among `src_paths` whose stem the test's stem contains,
    the same rule the test-map worker uses (`src/**/tests/` name-stem match).
    Stems under 3 characters never match: 'io' is inside everything."""
    t = _stem(test_path)
    out = []
    for s in src_paths:
        ss = _stem(s)
        if len(ss) >= 3 and ss in t:
            out.append(s)
    return out


# ---- run recipes -----------------------------------------------------------
# (regex over the repo-relative path, template). Templates may use {path},
# {dir}, {stem}, {name} (file name without extension), {parent} (name of the
# containing directory) and {g1}.. for the pattern's capture groups.
# Built-ins cover pytest, ClickHouse's stateless and
# integration suites, Go and Rust; LOOM_CODE_TEST_GATE_RUN_TEMPLATES (a JSON
# list of {"pattern": ..., "run": ...}) is consulted FIRST so a deployment
# can name its own harness. A path no recipe matches is run_unknown.
_BUILTIN_RECIPES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"^tests/queries/(0_stateless|1_stateful)/\d+_[^/]+\.(sql|sh|py|j2)$"),
        "tests/clickhouse-test {name}",
    ),
    (re.compile(r"^tests/integration/(test_[^/]+)/"), "pytest tests/integration/{g1}"),
    (re.compile(r"(^|/)test_[^/]+\.py$"), "pytest {path}"),
    (re.compile(r"(^|/)[^/]+_test\.py$"), "pytest {path}"),
    (re.compile(r"(^|/)[^/]+_test\.go$"), "go test ./{dir}/"),
    (re.compile(r"(^|/)[^/]+\.(test|spec)\.(ts|js|tsx|jsx|mjs)$"), "npx vitest run {path}"),
    (re.compile(r"(^|/)[^/]+_test\.rs$"), "cargo test --test {stem}"),
]


def _compile_overrides(raw: str) -> list[tuple[re.Pattern[str], str]]:
    if not (raw or "").strip():
        return []
    try:
        items = json.loads(raw)
    except ValueError:
        return []
    out: list[tuple[re.Pattern[str], str]] = []
    for it in items if isinstance(items, list) else []:
        try:
            out.append((re.compile(str(it["pattern"])), str(it["run"])))
        except (KeyError, TypeError, re.error):
            continue
    return out


def run_command_for(test_path: str, overrides_json: str = "") -> tuple[str, bool]:
    """(run, run_unknown). `run` is '' when no recipe matches; then
    run_unknown is True and the row says so instead of guessing."""
    p = (test_path or "").strip().lstrip("./")
    pp = PurePosixPath(p)
    ctx = {
        "path": p,
        "dir": str(pp.parent) if str(pp.parent) != "." else ".",
        "stem": pp.stem,
        "name": pp.name.rsplit(".", 1)[0],
        "parent": pp.parent.name,
    }
    for rx, tpl in [*_compile_overrides(overrides_json), *_BUILTIN_RECIPES]:
        m = rx.search(p)
        if m:
            groups = {f"g{i}": g or "" for i, g in enumerate(m.groups(), start=1)}
            try:
                return tpl.format(**ctx, **groups), False
            except (KeyError, IndexError, ValueError, AttributeError, TypeError):
                continue  # a template that does not format (a field it lacks, a stray brace)
    return "", True


# ---- assembly ----------------------------------------------------------------


@dataclass
class GateInputs:
    changed_paths: list[str]
    # definitions the change touches: {symbol_id, qualified_name, path, start_line}
    touched: list[dict[str, Any]]
    # reverse-edge reach: {symbol_id: {qualified_name, path, hop, roots, [via], [call_hop,
    # call_via], [direct], [callees]}} where roots is the touched symbol_ids this node
    # reaches (`test_links.Links.impacted`)
    impacted: dict[str, dict[str, Any]]
    # code_test_map rows for the change's source paths
    test_map: list[dict[str, Any]]
    # {path, callees}: test files calling other definitions of the edited files, most
    # first, capped by the caller's neighbor read limit
    neighbors: list[dict[str, Any]] = field(default_factory=list)
    # test file -> the edited Python module it is named after
    # (`test_conventions.named_test_path`)
    named: dict[str, str] = field(default_factory=dict)
    # touched symbol_id -> {executed, commit}: what a verified coverage run measured
    measured: dict[str, dict[str, Any]] = field(default_factory=dict)
    # {test_path, roots, confidence}: test files a verified coverage run measured executing
    # touched symbols, with the specificity of the map row that says so
    coverage: list[dict[str, Any]] = field(default_factory=list)
    run_overrides_json: str = ""
    limit: int = 30


@dataclass
class Gate:
    tests: list[dict[str, Any]] = field(default_factory=list)
    untested: list[dict[str, Any]] = field(default_factory=list)
    unlinked: list[dict[str, Any]] = field(default_factory=list)
    tests_total: int = 0
    # rows of `tests` before the limit that say `must_run`
    must_run_total: int = 0
    # leads left out of `tests` by the cut at `SHORT_LIST`, a lower bound limited to
    # the candidate rows read
    tests_unnamed: int = 0
    untested_total: int = 0
    unlinked_total: int = 0
    # touched source definitions no verified coverage run measured
    unmeasured: int = 0
    # touched source symbol_id -> `link_state`
    states: dict[str, str] = field(default_factory=dict)

    @property
    def obligations(self) -> bool:
        return bool(self.tests_total or self.untested_total)


def _links_to(roots: set[str], names: dict[str, str]) -> list[str]:
    return sorted(names[r] for r in roots if r in names)[:_LINKS_SHOWN]


# Tests a brief names to run first (`run_first`), all of them `must_run`.
# not a setting: a list short enough to run before the rest
RUN_FIRST = 5


def _stem_key(path: str) -> str:
    """A test file's directory and its name up to the first dot (`a.sql`, `a.expected`), a
    dotfile's whole name (`.env`)."""
    p = PurePosixPath(path)
    return f"{p.parent}/{p.name.split('.', 1)[0] or p.name}"


def _test_groups(tests: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The gate's rows as tests, each in the gate's order and the tests in the order of
    their first rows: rows that share a run command are one test, and a row with none joins
    the first test that holds a file of its directory and name (`_stem_key`, a case's
    expected output beside its script), else the test of the command-less rows of that name.
    Rows with different commands are never one test."""
    by_run: dict[str, list[int]] = {}
    for i, r in enumerate(tests):
        if r.get("run"):
            by_run.setdefault(str(r["run"]), []).append(i)
    groups = list(by_run.values())
    stems = [{_stem_key(str(tests[i]["test_path"])) for i in g} for g in groups]
    for i, r in enumerate(tests):
        if r.get("run"):
            continue
        stem = _stem_key(str(r["test_path"]))
        at = next((k for k, held in enumerate(stems) if stem in held), None)
        if at is None:
            groups.append([i])
            stems.append({stem})
        else:
            groups[at].append(i)
    return [[tests[i] for i in sorted(g)] for g in sorted(groups, key=min)]


# Paths a listed test names in `test_paths`: one run command can hold a whole directory.
_PATHS_SHOWN = 5


def run_first(
    tests: list[dict[str, Any]],
    *,
    tests_total: int,
    must_run_total: int,
    tests_unnamed: int,
) -> dict[str, Any]:
    """The first `RUN_FIRST` tests of a gate's `tests` rows (`_test_groups`) that hold a
    `must_run` row, in the gate's order, the strongest evidence first: the order puts every
    `must_run` row first, so such a test's first row says `must_run`, and a lead it holds
    runs by the same command. A test carries its first row's path, `why` and `evidence`, and
    its run command; a test of several files names the first `_PATHS_SHOWN` and counts them
    all. `must_run_left_out` counts the gate's `must_run` files under no listed test, and
    `others_left_out` its other test files under none, every one that does not say
    `must_run`, which `code.test_gate` lists or counts; `note` says both, and says plainly
    when no test is tied to the change, or how many tied files are left out with none
    listed. `tests_total`, `must_run_total` and `tests_unnamed` are the gate's counts of the
    rows `tests` was cut from: a row past `tests` and a lead the gate cut are counted, and
    the cut leads are a lower bound."""
    listed = [g for g in _test_groups(tests) if g[0].get("must_run")][:RUN_FIRST]
    shown = [r for rows in listed for r in rows]
    tied = sum(1 for r in shown if r.get("must_run"))
    left = must_run_total - tied
    others = tests_total + tests_unnamed - must_run_total - (len(shown) - tied)
    if listed:
        note = f"{len(listed)} test(s) tied to the change"
        note += f", {left} more tied file(s) left out" if left else ""
    elif left:
        note = f"{left} tied file(s) left out, none listed"
    else:
        note = "no test is tied to the change itself"
    if others:
        note += f"; {others} other test file(s) left out: code.test_gate lists or counts them"
    return {
        "tests": [
            {
                "test_path": rows[0]["test_path"],
                "run": next((str(r["run"]) for r in rows if r.get("run")), ""),
                "run_unknown": not any(r.get("run") for r in rows),
                "why": rows[0]["why"],
                "evidence": rows[0].get("evidence") or "",
                **(
                    {
                        "test_paths": [r["test_path"] for r in rows[:_PATHS_SHOWN]],
                        "test_paths_total": len(rows),
                    }
                    if len(rows) > 1
                    else {}
                ),
            }
            for rows in listed
        ],
        "must_run_left_out": left,
        "others_left_out": others,
        "note": note,
    }


def link_state(run: dict[str, Any] | None, linked: bool) -> str:
    """What the index knows of one definition's tests: what a verified coverage run
    measured of it when there is one (`executed`, `unexecuted`), else whether a call
    chain links a test to it (`linked`, `unlinked`)."""
    if run is None:
        return LINKED if linked else UNLINKED
    return EXECUTED if run.get("executed") else UNEXECUTED


def static_test_files(
    impacted: dict[str, dict[str, Any]],
) -> tuple[list[dict[str, Any]], set[str]]:
    """(per test file a call chain reaches the change from: its surest test node, whether
    that node uses the change itself (`must`: `direct`, at one hop) and whether it uses it
    only through a helper (`helped`, `use_nodes`), the touched symbol ids its tests link to
    and how many of its definitions the walk reaches; the touched symbol ids any test links
    to)."""
    files: dict[str, dict[str, Any]] = {}
    linked: set[str] = set()
    uses = use_nodes(impacted)

    def must(s: str, v: dict[str, Any]) -> bool:
        return s in uses and bool(v.get("direct"))

    def helped(s: str, v: dict[str, Any]) -> bool:
        return s in uses and not v.get("direct")

    # A test that uses the change itself first, then one that uses it through a helper
    # (`use_nodes`), then the nearest hop; within that the walk's own order stands (the
    # surest edge first), so the test a file's row names is the one the index is surest of.
    nodes = sorted(
        ((s, v) for s, v in impacted.items() if is_test_path(str(v.get("path") or ""))),
        key=lambda kv: (
            not must(*kv),
            not helped(*kv),
            int(kv[1].get("hop") or 0),
        ),
    )
    for s, v in nodes:
        roots = set(v.get("roots") or ())
        linked |= roots
        f = files.setdefault(
            str(v["path"]),
            {"node": v, "must": must(s, v), "helped": helped(s, v), "roots": set(), "callers": 0},
        )
        f["roots"] |= roots
        f["callers"] += 1
    return [{"path": p, **f} for p, f in files.items()], linked


def use_nodes(impacted: dict[str, dict[str, Any]]) -> set[str]:
    """The walk's nodes in test files (`is_test_path`) that use a touched definition and
    are no helper. A test node uses one when it is `direct`, or calls or takes as a fixture
    (`callees`) another test node that does; a node of a source file passes nothing on. A
    node that uses one and that another test node calls is a helper, support code rather
    than a test. Settled over the whole walk, so the order edges were read in is moot."""
    tests = {s: v for s, v in impacted.items() if is_test_path(str(v.get("path") or ""))}
    uses = {s for s, v in tests.items() if v.get("direct")}
    grew = True
    while grew:
        found = {
            s for s, v in tests.items() if s not in uses and uses & set(v.get("callees") or ())
        }
        uses |= found
        grew = bool(found)
    helpers = {c for s in uses for c in tests[s].get("callees") or () if c in uses}
    return uses - helpers


def _is_lead(row: dict[str, Any], must: set[str]) -> bool:
    """Whether a row is a lead (the module docstring says why): a neighbour, a test-map
    row, or a `static_call` row outside `must` (the files with a test that uses the change
    itself); never the named file."""
    if "named_for" in row:
        return False
    return row["why"] in (FILE_NEIGHBOR, TEST_MAP) or (
        row["why"] == STATIC_CALL and row["test_path"] not in must
    )


def _must_run(row: dict[str, Any], must: set[str]) -> bool:
    """Whether a row's test is tied to the change itself: not a lead, and not a stem
    partner (tied by a file name alone) unless it is the file named after an edited
    module. A lead may be cut at `SHORT_LIST`; a row that says `must_run` never is, and
    the order puts every such row first."""
    return not _is_lead(row, must) and (row["why"] != STEM_PARTNER or "named_for" in row)


# What ties a test-map row's test to the edited file, the surest first: the two changed
# together in merged PRs, then a name (the test's path, an include, a name the file
# registers). Last, a coverage run alone: one that a verified run measured
# executing a touched definition is a `coverage` row of its own, so a run left here
# executed some line of the file, as a suite that calls every function does for every one.
_COCHANGE, _NAMED, _RUN_ONLY = 0, 1, 2
# A test-map row of a test changed together with the file stands among the call chains, a
# lead after every row that is none, the leads whose test uses the change through a helper
# and the one-hop leads, and ahead of another lead chain of two or more calls: merged PRs
# that changed both are surer evidence than a longer path the graph walks to reach it.
_COCHANGE_HOP = 1.5


def _map_class(methods: list[str] | None) -> int:
    """The class of a test-map row from its methods; a row read without them is `_NAMED`."""
    found = set(methods or ())
    if "pr_cooccurrence" in found:
        return _COCHANGE
    return _RUN_ONLY if found and found <= {"coverage"} else _NAMED


def _chain(f: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """(the test a call chain names in a `static_test_files` file and how far it is, the
    row's fields)."""
    v, hop = f["node"], int(f["node"].get("hop") or 0)
    # a chain of calls names its own end, which a later edge can make surer than the first
    # edge's; a test that uses the change itself reaches no enclosing function
    end = str((v.get("call_via") if "call_hop" in v else v.get("via")) or "")
    if v.get("direct") and end == "enclosing":
        end = ""
    via = {"via": end} if end else {}
    return (
        f"{v.get('qualified_name', '')} reaches the change in {hop} hop(s)",
        {"hop": hop, "callers": int(f["callers"]), **via},
    )


def _test_rows(
    inp: GateInputs, names: dict[str, str]
) -> tuple[list[dict[str, Any]], set[str], int]:
    """(one row per test file under its strongest evidence, the touched symbol ids a
    static call chain links a test to, the leads left unnamed: see `SHORT_LIST`)."""
    rows: dict[str, dict[str, Any]] = {}
    rank: dict[str, tuple[int, int]] = {}  # test_path -> (touched definitions linked, tests)
    map_class: dict[str, int] = {}  # test_path -> `_map_class` of its test-map row

    def add(test_path: str, why: str, **extra: Any) -> bool:
        if not test_path or test_path in rows:
            return False
        run, unknown = run_command_for(test_path, inp.run_overrides_json)
        rows[test_path] = {
            "test_path": test_path,
            "why": why,
            "run": run,
            "run_unknown": unknown,
            **extra,
        }
        return True

    # 1. a changed test file is an obligation on its own evidence
    for p in inp.changed_paths:
        if is_test_path(p):
            add(p, CHANGED_TEST, evidence="in the diff")
    static, linked = static_test_files(inp.impacted)
    chains = {f["path"]: f for f in static}
    must = {str(f["path"]) for f in static if f["must"]}  # their rows are no leads
    # a lead whose test uses the change through a helper comes first among the leads
    helped = {str(f["path"]) for f in static if f["helped"]}

    # 2. tests a coverage run measured executing a touched definition. A file a call chain
    # links too keeps the chain's test name, `hop` and `callers`.
    for c in inp.coverage:
        tp, roots = str(c.get("test_path") or ""), set(c.get("roots") or ())
        links = _links_to(roots, names)
        evidence = f"a coverage run measured it executing {', '.join(links[:3])}"
        named, fields = _chain(chains[tp]) if tp in chains else ("", {})
        added = add(
            tp,
            COVERAGE,
            evidence=f"{evidence}; {named}" if named else evidence,
            links_to=links,
            confidence=round(float(c.get("confidence") or 0.0), 3),
            **fields,
        )
        if added:
            rank[tp] = (len(roots), int(fields.get("callers") or 0))
    # 3. tests a call chain reaches a touched definition from
    for f in static:
        named, fields = _chain(f)
        if add(
            f["path"], STATIC_CALL, evidence=named, links_to=_links_to(f["roots"], names), **fields
        ):
            rank[f["path"]] = (len(f["roots"]), int(f["callers"]))
    # 4. the test file named after a changed module; a row it already has says so too
    for tp, src in inp.named.items():
        add(tp, STEM_PARTNER, evidence=f"named after {src}", src_path=src)
        rows[tp]["named_for"] = src
    # 5. stem partners of changed source files among the test map's rows
    src_changed = [p for p in inp.changed_paths if not is_test_path(p)]
    for t in inp.test_map:
        tp = str(t.get("test_path") or "")
        partners = stem_partners(tp, src_changed)
        if partners:
            add(tp, STEM_PARTNER, evidence=f"stem of {partners[0]}", src_path=partners[0])
    # 6. the mined test map, the surest class first (`_map_class`), then the most confident
    for t in sorted(
        inp.test_map,
        key=lambda r: (_map_class(r.get("methods")), -float(r.get("confidence") or 0.0)),
    ):
        tp, methods = str(t.get("test_path") or ""), list(t.get("methods") or ())
        how = f" ({', '.join(methods)})" if methods else ""
        if add(
            tp,
            TEST_MAP,
            evidence=f"test map{how}, confidence {float(t.get('confidence') or 0.0):.2f}",
            src_path=str(t.get("src_path") or ""),
            confidence=round(float(t.get("confidence") or 0.0), 3),
        ):
            map_class[tp] = _map_class(methods)
    # 7. tests that call other definitions of the edited files, while the list is short:
    # about the file, not about any touched definition. Beside a stronger row they fill
    # the list; with nothing but leads every one is a candidate for the cut below.
    only_leads = all(_is_lead(r, must) for r in rows.values())
    for n in inp.neighbors if len(rows) < SHORT_LIST else ():
        if not only_leads and len(rows) >= SHORT_LIST:
            break
        callees = int(n.get("callees") or 0)
        add(
            str(n.get("path") or ""),
            FILE_NEIGHBOR,
            evidence=f"calls {callees} other definition(s) of the edited files",
            callees=callees,
        )

    order = partial(_row_order, rank=rank, map_class=map_class, must=must, helped=helped)
    ordered = sorted(rows.values(), key=order)
    for r in ordered:
        r["must_run"] = _must_run(r, must)
    leads = [r for r in ordered if _is_lead(r, must)]
    if len(leads) <= SHORT_LIST:
        return ordered, linked, 0
    # More than a short list of leads: the strongest are named beside every other row. A
    # neighbour the order tells apart from the first lead left out by its path alone is
    # not named; a chain or a test-map row is, since the order ranks it by what it is.
    tied = order(leads[SHORT_LIST])[:-1]
    shown = {
        id(r) for r in leads[:SHORT_LIST] if r["why"] != FILE_NEIGHBOR or order(r)[:-1] != tied
    }
    kept = [r for r in ordered if not _is_lead(r, must) or id(r) in shown]
    return kept, linked, len(ordered) - len(kept)


def _row_order(
    r: dict[str, Any],
    *,
    rank: dict[str, tuple[int, int]],
    map_class: dict[str, int],
    must: set[str],
    helped: set[str],
) -> tuple[Any, ...]:
    """A row named after an edited module stands at `_NAMED_ORDER` unless its kind is
    stronger, and a co-change test-map row at `_COCHANGE_HOP` among the call chains. Within
    a kind a row that is not a lead comes first, so every `must_run` row stands before every
    lead, and a lead with a test that uses the change through a helper (`helped`) before the
    other leads; then a file a call chain names a test in, the nearest hop first, then the
    file that links to more of the touched definitions (`rank`), then the one with more
    tests doing so (a module's own test file calls it from many tests, a bystander from
    one), then the surer test-map class, then the more specific map row: the file whose
    tests run lines few other tests reach. The path only makes the order total."""
    cochange = r["why"] == TEST_MAP and map_class.get(r["test_path"]) == _COCHANGE
    kind = _ORDER[STATIC_CALL] if cochange else _ORDER[r["why"]]
    hop = _COCHANGE_HOP if cochange else r.get("hop")
    return (
        min(kind, _NAMED_ORDER) if "named_for" in r else kind,
        _is_lead(r, must),
        _is_lead(r, must) and r["test_path"] not in helped,
        hop is None,
        float(hop or 0),
        -rank.get(r["test_path"], (0, 0))[0],
        -rank.get(r["test_path"], (0, 0))[1],
        -int(r.get("callees") or 0),
        map_class.get(r["test_path"], _COCHANGE),
        -float(r.get("confidence") or 0.0),
        r["test_path"],
    )


def build_gate(inp: GateInputs) -> Gate:
    names = {str(s.get("symbol_id") or ""): str(s.get("qualified_name") or "") for s in inp.touched}
    ordered, linked, unnamed = _test_rows(inp, names)

    # A touched source definition is `untested` only when a coverage run measured it
    # unexecuted, and `unlinked` when no run measured it and no call chain links a test to
    # it. File-level rows (a stem partner, the test map, a neighbour) say nothing about one
    # definition.
    untested: list[dict[str, Any]] = []
    unlinked: list[dict[str, Any]] = []
    unmeasured = 0
    states: dict[str, str] = {}
    for s in inp.touched:
        path = str(s.get("path") or "")
        if is_test_path(path):
            continue
        sid = str(s.get("symbol_id") or "")
        row = {
            "qualified_name": str(s.get("qualified_name") or ""),
            "path": path,
            "start_line": int(s.get("start_line") or 0),
        }
        run = inp.measured.get(sid)
        state = states[sid] = link_state(run, sid in linked)
        if run is None:
            unmeasured += 1
        if state == UNLINKED:
            unlinked.append(row)
        elif state == UNEXECUTED:
            untested.append({**row, "commit": str((run or {}).get("commit") or "")})
    untested.sort(key=lambda r: (r["path"], r["start_line"]))
    unlinked.sort(key=lambda r: (r["path"], r["start_line"]))

    lim = max(1, int(inp.limit or 30))
    return Gate(
        tests=ordered[:lim],
        untested=untested[:lim],
        unlinked=unlinked[:lim],
        tests_total=len(ordered),
        must_run_total=sum(1 for r in ordered if r["must_run"]),
        tests_unnamed=unnamed,
        untested_total=len(untested),
        unlinked_total=len(unlinked),
        unmeasured=unmeasured,
        states=states,
    )
