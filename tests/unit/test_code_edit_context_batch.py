"""code.edit_context(names=[...]): a bare name several files define returns the one
definition the batch's other names place, and lists the rest as candidates. A batch that
places nothing or only a test helper or a generated file, and a single name, return every
definition."""

from __future__ import annotations

import asyncio
from typing import Any
from unittest.mock import patch

import pytest

from server.observability import degradations
from server.settings import settings
from tests.unit.code_edit_fakes import GET_IN_X, EditRepo, code_plane_on, edit_row, run_edit_context

GET_IN_LIB = edit_row("get-lib", "lib.b::Cache::get", "lib/b.py")
GET_IN_TEST = edit_row("get-test", "tests.test_c::Stub::get", "tests/test_c.py")
GETS = [GET_IN_X, GET_IN_LIB, GET_IN_TEST]
OTHERS = [
    {"path": "lib/b.py", "qualified_name": "lib.b::Cache::get", "start_line": 10},
    {"path": "tests/test_c.py", "qualified_name": "tests.test_c::Stub::get", "start_line": 10},
]


@pytest.fixture(autouse=True)
def _intel_on(monkeypatch):
    code_plane_on(monkeypatch)


def _target(out: Any, name: str) -> Any:
    return next(target for target in out.edit_targets if target.name == name)


@pytest.mark.parametrize(
    ("unique_path", "picked_by"),
    [("pkg/a/x.py", "same_file"), ("pkg/a/y.py", "same_dir")],
)
def test_the_batch_places_a_bare_name_and_lists_the_other_definitions(unique_path, picked_by):
    unique = edit_row("open", "pkg.a::open_reader", unique_path)
    repo = EditRepo([*GETS, unique])
    out = run_edit_context(repo, names=["get", "open_reader"])
    assert [d.unit_id for d in out.definitions] == ["get-x", "open"]
    get = _target(out, "get")
    assert (get.status, get.definition_indices, get.picked_by) == ("resolved", [0], picked_by)
    assert get.candidates == OTHERS
    assert sorted(repo.bodies) == ["get-x", "open"], "no body is read for a candidate"
    assert repo.lookups == ["get", "open_reader"], "each name resolves once"
    placing = _target(out, "open_reader")
    assert not placing.candidates and "picked_by" not in placing.model_dump()
    # a caller's batch reads every name it holds: its trace counts no cut
    (trace,) = [t for t in repo.traces if t["route"] == "edit_context_named_batch"]
    assert trace["args"]["placed_n"] == 1 and "read_n" not in trace["args"]


@pytest.mark.parametrize(
    ("spelled", "served"),
    [
        ("pkg/a/x.py:close_reader", ["close", "get-x"]),
        # A line resolves to the definition holding it, not to the declaration another
        # file holds: the spelled file places `get`, not the declaration's directory.
        ("pkg/a/x.py:32", ["close", "get-x"]),
    ],
)
def test_a_spelled_path_places_a_bare_name(spelled, served):
    span = {"start_line": 30, "end_line": 40}
    close = {**edit_row("close", "pkg.a.x::close_reader", "pkg/a/x.py"), **span}
    declared = {**edit_row("close-declared", "pkg.a.x::close_reader", "lib/x.pyi", "scip"), **span}
    out = run_edit_context(EditRepo([*GETS, close, declared]), names=[spelled, "get"])
    assert [d.unit_id for d in out.definitions] == served
    get = _target(out, "get")
    assert (get.picked_by, get.candidates) == ("same_file", OTHERS)


@pytest.mark.parametrize(
    ("spelled", "elsewhere"),
    [
        # The lookup binds `pkg/io/reader.py` by suffix: the top-level `io/` is not named.
        ("io/reader.py:open_reader", "io/cache.py"),
        # No file of that name holds the symbol: the repository root is not named.
        ("reader.py:open_reader", "app.py"),
    ],
)
def test_a_spelled_path_that_holds_no_definition_of_its_name_places_nothing(spelled, elsewhere):
    rows = [
        edit_row("get-elsewhere", "elsewhere::Cache::get", elsewhere),
        GET_IN_LIB,
        edit_row("open", "pkg.io.reader::open_reader", "pkg/io/reader.py"),
    ]
    get = _target(out := run_edit_context(EditRepo(rows), names=[spelled, "get"]), "get")
    assert [out.definitions[i].unit_id for i in get.definition_indices] == [
        "get-elsewhere",
        "get-lib",
    ]
    assert not get.candidates and "picked_by" not in get.model_dump()


def test_both_tiers_of_the_placed_definition_stay_and_the_mcp_reply_keeps_the_candidates():
    from server.transport.lean_results import mcp_op_result

    header = {
        **edit_row("get-x-scip", "pkg.a.x::Reader::get", "pkg/a/x.pyi", "scip"),
        "end_line": 10,
    }
    repo = EditRepo(
        [GET_IN_X, GET_IN_LIB, header, edit_row("open", "pkg.a::open_reader", "pkg/a/x.py")]
    )
    out = run_edit_context(repo, names=["get", "open_reader"])
    get = _target(out, "get")
    assert [out.definitions[i].unit_id for i in get.definition_indices] == ["get-x", "get-x-scip"]
    assert (get.status, get.picked_by, get.candidates) == ("resolved", "same_file", OTHERS[:1])
    lean = mcp_op_result("code.edit_context", out.model_dump(mode="json"), {}, None)
    assert lean["edit_targets"][0]["candidates"] == OTHERS[:1]
    assert lean["edit_targets"][0]["picked_by"] == "same_file"
    assert "picked_by" not in lean["edit_targets"][1]


def test_placed_overloads_stay_ambiguous():
    by_key = {**GET_IN_X, "symbol_id": "get-x-key", "signature": "def get(self, key)"}
    repo = EditRepo(
        [GET_IN_X, by_key, GET_IN_LIB, edit_row("open", "pkg.a::open_reader", "pkg/a/x.py")]
    )
    get = _target(out := run_edit_context(repo, names=["get", "open_reader"]), "get")
    assert [out.definitions[i].unit_id for i in get.definition_indices] == ["get-x", "get-x-key"]
    assert (get.status, get.picked_by, get.candidates) == ("ambiguous", "same_file", OTHERS[:1])


def test_a_placed_name_lists_as_many_candidates_as_a_name_returns_bodies():
    from server.code.app.symbol.symbol import MAX_DEFINITIONS

    elsewhere = [edit_row(f"get-{i}", f"lib.m{i}::C::get", f"lib/m{i}/c.py") for i in range(12)]
    repo = EditRepo([GET_IN_X, *elsewhere, edit_row("open", "pkg.a::open_reader", "pkg/a/x.py")])
    get = _target(run_edit_context(repo, names=["get", "open_reader"]), "get")
    assert get.picked_by == "same_file"
    assert [c["path"] for c in get.candidates] == [r["path"] for r in elsewhere[:MAX_DEFINITIONS]]


@pytest.mark.parametrize(
    ("helper_path", "placing_path"),
    [
        ("tests/helpers.py", "tests/test_io.py"),  # a test in the batch, a fake beside it
        ("src/io/reader_test.py", "src/io/open.py"),  # a test file beside the source
        ("src/io/mock_reader.go", "src/io/open.go"),  # a generated mock beside the source
        ("src/io/reader_pb2.py", "src/io/open.py"),  # a generated module beside the source
    ],
)
def test_a_helper_or_a_generated_file_is_not_placed_while_a_source_file_defines_the_name(
    helper_path, placing_path
):
    loads = [
        edit_row("load-reader", "src.reader::Reader::load", "src/reader.py"),
        edit_row("load-cache", "src.cache::Cache::load", "src/cache/cache.py"),
        edit_row("load-fake", "fakes::FakeReader::load", helper_path),
    ]
    repo = EditRepo([*loads, edit_row("placing", "io::test_load_roundtrip", placing_path)])
    load = _target(out := run_edit_context(repo, names=["load", "test_load_roundtrip"]), "load")
    assert [out.definitions[i].unit_id for i in load.definition_indices] == [
        "load-reader",
        "load-cache",
        "load-fake",
    ]
    assert load.status == "ambiguous" and not load.candidates
    assert "picked_by" not in load.model_dump()


@pytest.mark.parametrize(
    ("fake_path", "names", "picked_by"),
    [
        # A test file beside the source definition ties with it on the directory.
        ("src/io/reader_test.py", ["load", "open_reader"], "same_dir"),
        # A test named in the batch holds a fake: its file ties with the source file.
        ("tests/test_io.py", ["load", "open_reader", "test_roundtrip"], "same_file"),
        # A generated module beside the source definition.
        ("src/io/reader_pb2.py", ["load", "open_reader"], "same_dir"),
    ],
)
def test_a_helper_beside_a_source_definition_does_not_keep_it_from_being_placed(
    fake_path, names, picked_by
):
    placing_path = "src/io/reader.py" if picked_by == "same_file" else "src/io/open.py"
    rows = [
        edit_row("load-reader", "src.io.reader::Reader::load", "src/io/reader.py"),
        edit_row("load-fake", "fakes::FakeReader::load", fake_path),
        edit_row("load-cache", "lib.cache::Cache::load", "lib/cache.py"),
        edit_row("open", "src.io::open_reader", placing_path),
        edit_row("roundtrip", "tests.test_io::test_roundtrip", "tests/test_io.py"),
    ]
    load = _target(out := run_edit_context(EditRepo(rows), names=names), "load")
    assert [out.definitions[i].unit_id for i in load.definition_indices] == ["load-reader"]
    assert (load.status, load.picked_by) == ("resolved", picked_by)
    assert [c["path"] for c in load.candidates] == [fake_path, "lib/cache.py"]


def test_one_source_definition_is_placed_only_by_its_own_file_or_directory():
    rows = [
        edit_row("load-reader", "src.io.reader::Reader::load", "src/io/reader.py"),
        edit_row("load-fake", "tests.test_io::FakeReader::load", "tests/test_io.py"),
        edit_row("open", "src.io::open_reader", "src/io/open.py"),
        edit_row("roundtrip", "tests.test_io::test_roundtrip", "tests/test_io.py"),
    ]
    near_source = _target(run_edit_context(EditRepo(rows), names=["load", "open_reader"]), "load")
    assert (near_source.picked_by, near_source.definition_indices) == ("same_dir", [0])
    assert [c["path"] for c in near_source.candidates] == ["tests/test_io.py"]
    near_fake = _target(
        out := run_edit_context(EditRepo(rows), names=["load", "test_roundtrip"]), "load"
    )
    assert [out.definitions[i].unit_id for i in near_fake.definition_indices] == [
        "load-reader",
        "load-fake",
    ]
    assert not near_fake.candidates and "picked_by" not in near_fake.model_dump()


def test_a_test_in_the_batch_places_a_name_only_test_paths_define():
    fakes = [
        edit_row("fake-unit", "tests.unit.fakes::make_reader", "tests/unit/fakes.py"),
        edit_row("fake-io", "tests.helpers::make_reader", "tests/helpers.py"),
    ]
    repo = EditRepo(
        [*fakes, edit_row("roundtrip", "tests.test_io::test_roundtrip", "tests/test_io.py")]
    )
    made = _target(
        out := run_edit_context(repo, names=["make_reader", "test_roundtrip"]), "make_reader"
    )
    assert [out.definitions[i].unit_id for i in made.definition_indices] == ["fake-io"]
    assert (made.picked_by, [c["path"] for c in made.candidates]) == (
        "same_dir",
        ["tests/unit/fakes.py"],
    )


@pytest.mark.parametrize(
    "names",
    [
        ["get", "open_reader"],  # nothing shares a file or a directory
        ["get"],  # a single bare name in a batch
        ["get", "put"],  # two bare names several files define
    ],
)
def test_a_batch_that_places_nothing_returns_every_definition(names):
    puts = [
        edit_row("put-lib", "lib.b::Cache::put", "lib/b.py"),
        edit_row("put-x", "x.y::W::put", "x/y.py"),
    ]
    repo = EditRepo([*GETS, *puts, edit_row("open", "other.z::open_reader", "other/z.py")])
    out = run_edit_context(repo, names=names)
    get = _target(out, "get")
    assert [out.definitions[i].unit_id for i in get.definition_indices] == [
        "get-x",
        "get-lib",
        "get-test",
    ]
    assert get.status == "ambiguous" and not get.candidates
    assert all("picked_by" not in target.model_dump() for target in out.edit_targets)


def test_a_single_name_returns_every_definition():
    out = run_edit_context(EditRepo(GETS), name="get")
    assert [d.unit_id for d in out.definitions] == ["get-x", "get-lib", "get-test"]
    assert out.ambiguous and not out.candidates and not out.edit_targets


def test_a_batch_of_single_definition_names_carries_no_picked_by_and_no_candidates():
    rows = [
        edit_row("open", "pkg.a.x::open_reader", "pkg/a/x.py"),
        edit_row("close", "pkg.a.y::close_reader", "pkg/a/y.py"),
    ]
    repo = EditRepo(rows)
    out = run_edit_context(repo, names=["open_reader", "pkg/a/y.py:close_reader", "missing"])
    assert [(d.unit_id, d.body) for d in out.definitions] == [
        ("open", "<body open>"),
        ("close", "<body close>"),
    ]
    plain = {
        "candidates": [],
        "resolved_by": "",
        "presence": [],
        "hierarchy": {},
        "documented_in": [],
    }
    targets = [target.model_dump() for target in out.edit_targets]
    assert all(target.pop("trace_run_id") for target in targets[:2])
    assert targets == [
        {"name": "open_reader", "status": "resolved", "definition_indices": [0], **plain},
        {
            "name": "pkg/a/y.py:close_reader",
            "status": "resolved",
            "definition_indices": [1],
            **plain,
            "resolved_by": "file_symbol",
        },
        {
            "name": "missing",
            "status": "not_found",
            "definition_indices": [],
            **plain,
            "trace_run_id": "",
        },
    ]
    assert repo.lookups.count("missing") == 1, "a name that resolves nothing is not read twice"


def test_a_line_inside_a_lambda_resolves_with_its_enclosing_function():
    """The enclosing function is the lambda's context: the target resolves, so its related
    reads run, and the single-name answer is not ambiguous."""
    run = {**edit_row("run", "jobs.publish::publish", "jobs/publish.py"), "end_line": 40}
    inner = {
        **edit_row("cb", "jobs.publish::publish::$lambda", "jobs/publish.py"),
        "start_line": 20,
    }
    inner["end_line"] = 25
    repo = EditRepo([run, inner])
    out = run_edit_context(repo, names=["jobs/publish.py:22", "jobs/publish.py:30"])
    lambda_line = _target(out, "jobs/publish.py:22")
    assert lambda_line.status == "resolved"
    assert [out.definitions[i].unit_id for i in lambda_line.definition_indices] == ["cb", "run"]
    assert _target(out, "jobs/publish.py:30").status == "resolved"
    assert run_edit_context(repo, name="jobs/publish.py:22").ambiguous is False


def test_changed_lines_of_one_definition_read_it_once():
    """Lines of one hunk read their file's rows once, and names that resolve to the same
    definition share one read; each name still points at it."""
    span = {"start_line": 30, "end_line": 40}
    close = {**edit_row("close", "pkg.a.x::close_reader", "pkg/a/x.py"), **span}
    repo = EditRepo([GET_IN_X, close])
    names = ["pkg/a/x.py:31", "pkg/a/x.py:35", "pkg/a/x.py:12", "pkg/a/x.py:50"]
    out = run_edit_context(repo, names=names)
    # one read resolves all four lines and lists the miss's nearest functions, and each of
    # the two definitions reads its test links once
    assert repo.file_reads.count("pkg/a/x.py") == 1 + 2
    assert [d.unit_id for d in out.definitions] == ["close", "get-x"]
    assert sorted(repo.bodies) == ["close", "get-x"]
    assert [(t.status, t.definition_indices) for t in out.edit_targets] == [
        ("resolved", [0]),
        ("resolved", [0]),
        ("resolved", [1]),
        ("not_found", []),
    ]
    # nearest first: close ends at 40, get-x at 20
    assert [c["qualified_name"] for c in out.edit_targets[3].candidates] == [
        "pkg.a.x::close_reader",
        GET_IN_X["qualified_name"],
    ]


@pytest.mark.parametrize("owner_has_examples", [True, False])
def test_the_owning_type_and_the_test_links_are_read_together(owner_has_examples):
    """The test links stand in only when the owning type has no example either, but
    their read starts beside the owning type's: with the owner's example the two meet
    before either answers."""
    from server.code.app.symbol import symbol as h

    started: dict[str, asyncio.Event] = {}

    async def met(name: str, other: str) -> None:
        started.setdefault(name, asyncio.Event()).set()
        await asyncio.wait_for(started.setdefault(other, asyncio.Event()).wait(), 5)

    example = {"path": "tests/test_x.py", "line": 3, "evidence": "call"}

    async def owner(*_a, **_k):
        await met("owner", "links")
        return {"examples": [example]} if owner_has_examples else {}

    async def links(*_a, **_k):
        await met("links", "owner")
        return {"tests": [{"test_path": "tests/test_x.py"}], "test_link_state": "linked"}

    repo = EditRepo([edit_row("open", "pkg.a::open_reader", "pkg/a/x.py")])
    with patch.object(h, "_owner_context", new=owner), patch.object(h, "_test_links", new=links):
        (unit,) = run_edit_context(repo, names=["open_reader"]).definitions
    if owner_has_examples:
        assert unit.examples == [example] and not unit.tests
    else:
        assert unit.test_link_state == "linked" and unit.tests


def test_two_spellings_of_one_definition_keep_each_its_own_disclosure():
    """A name that reached the definition through another form (`resolved_by`) reads it
    apart from a name that reached it directly, so each target discloses its own form."""
    from server.code.app.symbol import symbol as h

    repo = EditRepo([GET_IN_X])

    async def resolve(r, org, ns, *, symbol_id, name):
        row = dict(GET_IN_X)
        if name == "pkg/a/x.py:get":
            row["resolved_by"] = "file_symbol"
        return [row]

    with patch.object(h, "_resolve_symbols", new=resolve):
        out = run_edit_context(repo, names=["pkg.a.x::Reader::get", "pkg/a/x.py:get"])
    assert [(t.name, t.resolved_by) for t in out.edit_targets] == [
        ("pkg.a.x::Reader::get", ""),
        ("pkg/a/x.py:get", "file_symbol"),
    ]
    assert [d.unit_id for d in out.definitions] == ["get-x"]


@pytest.mark.parametrize("owner_has_examples", [True, False])
def test_a_dropped_test_link_read_leaves_no_degradation(owner_has_examples):
    """The links read runs beside the owning type's; when the owner's example drops the
    links, the note their read recorded (a timeout) goes with them."""
    from server.code.app.symbol import symbol as h

    example = {"path": "tests/test_x.py", "line": 3, "evidence": "call"}
    noted = asyncio.Event()

    async def owner(*_a, **_k):
        await noted.wait()  # the links read has recorded its note before the owner answers
        return {"examples": [example]} if owner_has_examples else {}

    async def links(*_a, **_k):
        degradations.partial("code_index", "enrichment_skipped", "TimeoutError")
        noted.set()
        return {}

    notes: list[Any] = []
    with patch.object(h, "_owner_context", new=owner), patch.object(h, "_test_links", new=links):
        run_edit_context(
            EditRepo([edit_row("o", "pkg.a::f", "pkg/a/x.py")]),
            after=lambda: notes.extend(degradations.current()),
            names=["f"],
        )
    # the fake repo has no hash or neighbour reads: those legs note an AttributeError
    timed_out = [n for n in notes if "(TimeoutError)" in n]
    expected = [] if owner_has_examples else ["code_index: enrichment_skipped (TimeoutError)"]
    assert timed_out == expected


def test_a_line_and_a_name_with_the_same_rows_keep_each_its_own_read():
    """A `path:line` reads the definitions nested at the line as its context, a name as
    alternatives: the two read apart even when they reach the same rows."""
    from server.code.app.symbol import symbol as h
    from server.code.app.symbol.resolve import AtLine

    outer = {**edit_row("run", "jobs.publish::publish", "jobs/publish.py"), "end_line": 40}
    inner = {**edit_row("cb", "jobs.publish::callback", "jobs/publish.py"), "start_line": 20}
    inner["end_line"] = 25
    repo = EditRepo([outer, inner])

    async def at_lines(r, org, ns, locations):
        return {loc: AtLine([dict(inner), dict(outer)], []) for loc in locations}

    async def resolve(r, org, ns, *, symbol_id, name):
        return [dict(inner), dict(outer)]

    with (
        patch.object(h, "symbols_at_locations", new=at_lines),
        patch.object(h, "_resolve_symbols", new=resolve),
    ):
        out = run_edit_context(repo, names=["jobs/publish.py:22", "callback"])
    assert [(t.name, t.status) for t in out.edit_targets] == [
        ("jobs/publish.py:22", "resolved"),
        ("callback", "ambiguous"),
    ]


def test_a_test_link_walk_the_owner_drops_is_not_waited_for(monkeypatch):
    """With the owning type's example the links read is cancelled before the call answers;
    the long bound leaves the cancel as the only way the walk can end that soon."""
    from server.code.app.symbol import symbol as h

    monkeypatch.setattr(settings, "code_enrich_timeout_s", 60.0)

    example = {"path": "tests/test_x.py", "line": 3, "evidence": "call"}
    cancelled = []
    walking = asyncio.Event()

    async def owner(*_a, **_k):
        await walking.wait()
        return {"examples": [example]}

    async def links(*_a, **_k):
        walking.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise
        return {}

    repo = EditRepo([edit_row("open", "pkg.a::open_reader", "pkg/a/x.py")])
    seen_on_return: list[bool] = []
    with patch.object(h, "_owner_context", new=owner), patch.object(h, "_test_links", new=links):
        (unit,) = run_edit_context(
            repo, after=lambda: seen_on_return.extend(cancelled), names=["open_reader"]
        ).definitions
    assert unit.examples == [example]
    assert seen_on_return == [True]


@pytest.mark.parametrize(
    ("matched_text", "served"),
    [
        pytest.param("<body get-x>", True, id="the-line-still-holds-the-match"),
        pytest.param("return self.value", False, id="the-line-changed"),
    ],
)
def test_a_definition_whose_source_no_longer_holds_the_match_is_not_served(
    monkeypatch, matched_text, served
):
    """A literal match placed the edit in `Reader.get`, whose body the runner reads as
    the one line `<body get-x>`: fails when the definition is served though its body
    does not hold the matched text at that line, or when the refusal is not traced and
    counted as an abstention."""
    from server.code.app.symbol import edit_target
    from server.code.app.symbol import symbol as h

    match = {"path": "pkg/a/x.py", "line": 10, "text": matched_text}

    async def located(_input: Any) -> edit_target.EditTarget:
        return edit_target.EditTarget(name="pkg/a/x.py:10", rows=[GET_IN_X], matches=[match])

    spans: list[dict[str, Any]] = []
    monkeypatch.setattr(edit_target, "locate_edit_target", located)
    monkeypatch.setattr(h, "set_code_span_attributes", lambda **attrs: spans.append(attrs))
    repo = EditRepo([GET_IN_X])
    out = run_edit_context(repo, name="pkg/a/x.py", clues=[matched_text])
    assert bool(out.definitions) is served and out.trace_run_id
    assert repo.bodies == ["get-x"]
    refused = [attrs for attrs in spans if attrs.get("route") == "file_clues_unverified"]
    assert [attrs["abstain"] for attrs in refused] == ([] if served else [True])
