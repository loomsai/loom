"""code.search definition leg: the names a query spells out as code are read from the
symbol table, and the chunks that define each name spelled with its owner, then the
first other one, are served directly after the first unit of the ranking, never above
it. The innermost frames of a pasted Python traceback are read by file and name and
served there first, each as the chunk that holds its source line, and the names are
then read outside the traceback. A caller that searches with the opening of a report
sends the report for the leg to read, and a name a long report writes without an owner
places no class. A plain word is never looked up, an owner is kept as written, an
ambiguous name is dropped, a name the text only calls from pasted Python names no
method, and the fusion, every stage that orders the ranking and the confidence of the
other units are those of the same search without the leg. The functions that hold a
hyphenated literal or a long option the text marks as code, read from chunk content as
whole tokens, take the places the frames and names leave."""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any
from unittest.mock import patch

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.code.app import search as cs
from server.code.app import search_legs
from server.code.app.search.definitions import (
    _CONTINUED,
    _LITERAL_CHUNKS,
    _LITERAL_SECONDS,
    _MAX_FRAMES,
    _MAX_LITERALS,
    _MAX_NAMES,
    _SYMBOLS_PER_NAME,
    _held_definitions,
    _literal_seconds,
    _place_definitions,
    _traces,
    frame_definitions,
    literal_definitions,
    named_definitions,
)
from server.code.app.search.rerank import _PICK_SYSTEM
from server.code.app.symbol.trace import _MAX_PATH_PARTS, python_frame_paths
from server.code.domain.extract.lang_typescript import parse_typescript
from server.code.domain.extract.treesitter import parse_cpp
from server.code.domain.idents import (
    _MAX_LITERAL_CHARS,
    marked_literals,
    spelled_names,
    whole_literal_pattern,
)
from server.code.domain.search_scope import build_scope
from server.code.domain.units import CodeUnit
from server.code.store.index import CodeRepo
from server.core.ch import statement_timeout_var
from server.core.ch_params import FIELD_BYTES
from server.core.datetimes import naive_utc_now
from server.llm.client import LLMResult
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, view

# The scalar code repository these tests model (none is configured by default).
pytestmark = pytest.mark.usefixtures("scalar_code_repo")


def _names(query: str, limit: int = 32) -> list[str]:
    return [".".join(name) for name in spelled_names(query, limit)[0]]


def _pasted_calls(query: str, limit: int = 32) -> list[str]:
    return sorted(name[0] for name in spelled_names(query, limit)[1])


# ---- the names a query spells out ---------------------------------------------------


def test_a_called_backticked_qualified_or_code_shaped_name_is_spelled_out() -> None:
    assert _names("timesince() is off by one month") == ["timesince"]
    assert _names("how does `Field` validate") == ["Field"]
    assert _names("why is bulk_update slow") == ["bulk_update"]
    assert _names("who calls executeStep") == ["executeStep"]
    assert _names("SQLCompiler and S3Queue and _resolve") == ["SQLCompiler", "S3Queue", "_resolve"]
    assert _names("PipelineExecutor::executeStep hangs") == ["PipelineExecutor.executeStep"]
    # a qualified spelling counts whatever its member looks like
    assert _names("Query.combine drops an alias") == ["Query.combine"]
    assert _names("see pkg.db.models") == ["pkg.db.models"]
    assert _names("parser->_actions is empty") == ["parser._actions"]


def test_a_receiver_is_no_owner_and_any_other_owner_stays_as_written() -> None:
    assert _names("self.check_filterable(value) raises") == ["check_filterable"]
    assert _names("cls.from_db() then this.fooBar() then super.save_base()") == [
        "from_db",
        "fooBar",
        "save_base",
    ]
    assert _names("`self.save`, Self::build()") == ["save", "build"]
    # the member behind a receiver is a name only as a bare word would be
    assert _names("self.cache is stale and self.query.add_q() fails") == ["query.add_q"]
    # and a receiver is no name by itself, called or backticked
    assert _names("super() or cls() or `self`") == []
    # a library module, a variable or a class is an owner, not a receiver
    assert _names("json.dumps(payload) and qs.bulk_update(objs)") == [
        "json.dumps",
        "qs.bulk_update",
    ]
    assert _names("os.path.join() or ModelAdmin.lookup_allowed()") == [
        "os.path.join",
        "ModelAdmin.lookup_allowed",
    ]
    assert _names("this->executeStep() and self->flush_all()") == ["executeStep", "flush_all"]


def test_a_member_of_something_that_is_not_a_name_is_no_name() -> None:
    # the owner is a call, a subscript or a template: the text does not spell it
    assert _names("qs.filter(a=1).values_list('x')") == ["qs.filter"]
    assert _names("get_parser()._actions and parsers[0]._actions") == ["get_parser"]
    assert _names("requests.get(url).raise_for_status()") == ["requests.get"]
    assert _names("rows[0]->flush_all() or Foo<T>::do_work()") == []
    assert _names("super().save_base() and cls().from_db()") == []
    assert _names("call .save_base() on it") == []


def test_a_plain_word_is_never_a_name() -> None:
    assert _names("how does the cache handle a timeout during get") == []
    assert _names("Field validation runs before the Model is saved") == []
    # a plural marker is not a call, a path component is not a name, one letter is not one
    assert _names("which model(s) and class(es) define it") == []
    assert _names("in pkg/db/models/query.py or tests/test_bulk_update.py") == []
    assert _names("see https://example.com/blob/abc/query_utils.py#L3") == []
    assert _names("f(x) and e.g. this") == []
    # an acronym or its plural is not code-shaped
    assert _names("the HTTP URLs and their IDs") == []


def test_a_slash_between_two_names_separates_alternatives_and_a_path_names_nothing() -> None:
    assert _names("select_related/prefetch_related is slow") == [
        "select_related",
        "prefetch_related",
    ]
    assert _names("bulk_create()/bulk_update() ignore it") == ["bulk_create", "bulk_update"]
    assert _names("`QuerySet`/`Manager` and obj.save_all()/obj.drop_all().") == [
        "QuerySet",
        "Manager",
        "obj.save_all",
        "obj.drop_all",
    ]
    # plain words stay plain on either side of a slash
    assert _names("and/or input/output GET/POST") == []
    # a path: a second slash, a file extension after the slash, or a slash at the edge
    assert _names("under pkg/db/query_utils or pkg/query_utils.py:12") == []
    assert _names("in the test_utils/ directory, not /query_utils") == []
    assert _names("http://localhost:8000/admin_site") == []
    # which a path elsewhere in the query does not make of an alternative
    assert _names("pkg/db/query_utils then save_all/drop_all") == ["save_all", "drop_all"]


def test_names_come_in_reading_order_once_each_and_stop_at_the_limit() -> None:
    query = "bulk_update() then save_base then self.bulk_update again and `bulk_update`"
    assert _names(query) == ["bulk_update", "save_base"]
    assert _names("a_b c_d e_f g_h", limit=2) == ["a_b", "c_d"]


_PASTED = """\
`str.len()` is off by one, see `pad_to`.

```Python
import pkg
from pkg.signing import dumps

class Report(pkg.Base):
    def render(self, rows):
        self.pad_to(len(rows))
        return dumps(Query(rows).combine(rows))

report = Report()
print(render_all(report), len(report.rows))
```

It prints nothing. Calling render() by hand works.
"""


def test_a_name_only_called_without_a_receiver_in_pasted_python_is_told_apart() -> None:
    assert _names(_PASTED) == [
        "str.len",
        "pad_to",
        "pkg.signing",
        "Report",
        "pkg.Base",
        "render",
        "len",
        "dumps",
        "Query",
        "print",
        "render_all",
        "report.rows",
    ]
    # `pad_to` is backticked and called on `self`; `render` is defined by the code and
    # called in a sentence; `Report` is defined there; `str.len` has an owner
    assert _pasted_calls(_PASTED) == ["Query", "dumps", "len", "print", "render_all"]
    # a receiver in the code, a spelling in the prose or the name's own `def` line each
    # make it a name like any other
    assert _pasted_calls("```python\nself.len()\nlen(rows)\n```") == []
    assert _pasted_calls("`len()` is wrong\n```python\nlen(rows)\n```") == []
    assert _pasted_calls("```python\nlen(rows)\n```\nlen() is wrong") == []
    assert _pasted_calls("```python\nasync def  save_all(rows):\n    save_all(rows)\n```") == []
    assert _pasted_calls("```python\nundef save_all(rows)\n```") == ["save_all"]
    # a name that is not called is not one, in the code or outside it
    assert _pasted_calls("```python\nsorted(rows, key=sort_key)\n```") == ["sorted"]
    # a mention past the last name kept is still read
    assert _pasted_calls("```py\nlen(rows)\n```\na_b then `len()`", limit=1) == []
    assert _names("```py\nlen(rows)\n```\na_b then `len()`", limit=1) == ["len"]


def test_only_a_fenced_block_marked_as_python_is_pasted_python() -> None:
    def fenced(opening: str, closing: str = "```") -> list[str]:
        return _pasted_calls(f"It fails.\n{opening}\nlen(rows)\n{closing}\n")

    assert fenced("```python") == fenced("```py") == fenced("~~~ Python3", "~~~") == ["len"]
    # as a browser sends it, indented under a list item, or cut before its closing fence
    assert fenced("```python\r", "```\r") == fenced("  ```python", "  ```") == ["len"]
    assert _pasted_calls("```python\nlen(rows)") == ["len"]
    # a fence that names no language, or another one, may hold output: `len()` in an
    # error message is how the message spells a method
    assert fenced("```") == fenced("```pytb") == fenced("```python-traceback") == []
    assert fenced("```console") == fenced("```cpp") == []
    # the block ends at its closing fence, and a line of the query is no block
    assert _pasted_calls("```python\nx = 1\n```\nlen(rows) fails") == []
    assert _pasted_calls("see ```python len(rows) ```") == []
    assert _pasted_calls("len(rows) fails") == []


def test_what_a_python_block_holds_besides_its_code_is_no_pasted_python() -> None:
    def block(line: str, indent: str = "") -> list[str]:
        lines = ["```python", ">>> obj.save(force=True)", line, "```"]
        return _pasted_calls("\n".join(indent + each for each in lines))

    # a session or an error pasted under the reproducer: the interpreter's line, one
    # with the module of its class, pytest's, and each in a block under a list item
    assert block("ValueError: save() prohibited to prevent data loss") == []
    assert block("pkg.errors.Unsaved: save() prohibited") == []
    assert block("E   ValueError: save() prohibited") == []
    assert block("ValueError: save() prohibited", indent="  ") == []
    # a traceback with no frame in a file is not taken out before the names are read
    stdin = 'Traceback (most recent call last):\n  File "<stdin>", line 1, in <module>'
    assert block(f"{stdin}\nValueError: save() prohibited") == []
    # a warning leads with the path of its line
    assert block("/app/x.py:3: DeprecationWarning: save() is deprecated") == []
    assert block("  ./x-y/x.py:3: UserWarning: save() is deprecated") == []
    # a comment and a string spell a method like a sentence does; the code beside them
    # is still pasted Python, and so is a call in a line that only has a colon further in
    assert block("obj.save()  # save() should not raise") == []
    assert block('print("save() failed")') == ["print"]
    assert block("log('save() failed', len(rows))") == ["len", "log"]
    assert block('"""\nsave() must not raise.\n"""\nlen(rows)') == ["len"]
    assert block("ValueError: save() prohibited\nlen(rows)") == ["len"]
    assert block("for row in rows: save(row)") == ["save"]
    assert block("rows = {'key': load(path)}") == ["load"]
    # a quote in a comment opens no string, a `#` in a string no comment, and an
    # escaped quote does not close its string
    assert block("# don't\nsave(row)  # isn't") == ["save"]
    assert block('print("# of rows", len(rows))') == ["len", "print"]
    assert block(r'print("a \" save() b", len(rows))') == ["len", "print"]
    # a string that never closes ends with its line, or with the block when it opens
    # with three quotes; one continued over a line end goes on, with either line end
    # and either quote
    assert block("print('save() failed\nlen(rows)") == ["len", "print"]
    assert block('"""save() failed\nlen(rows)') == []
    continued = "print('a\\\nsave() b', len(rows))"
    for line in (continued, continued.replace("'", '"')):
        assert block(line) == ["len", "print"], line
        pasted = f"```python\n{line}\n```".replace("\n", "\r\n")
        assert _pasted_calls(pasted) == ["len", "print"], line
    # a string the text was cut in after a backslash ends with the text
    assert _pasted_calls("```python\nlog('save() failed \\") == ["log"]
    assert _pasted_calls('```python\nlog("save() failed \\') == ["log"]
    # a call inside an f-string is in a string: it is read as one outside a block
    assert block("print(f'saved: {save(row)}')") == ["print"]
    # code has the shape of a line of output in these, and its call is read as one
    # outside a block too
    for code in (
        "rows: list = load(path)",
        "rows: list = field(default_factory=load)",
        "else: load(path)",
        "try: load(path)",
        "finally: load(path)",
        "    key: load(path),",
    ):
        assert block(code) == [], code
    assert block("file.py:12: UserWarning: load() is slow") == []
    # output that leads with no name and colon cannot be told from code
    assert block("save() was called twice") == ["save"]


# ---- the definitions read for them --------------------------------------------------


def _sym(name: str, qualified: str, path: str, kind: str = "function") -> dict[str, Any]:
    return {"name": name, "qualified_name": qualified, "path": path, "kind": kind}


_SYMBOLS = [
    _sym("bulk_update", "pkg.query::QuerySet::bulk_update", "pkg/query.py"),
    _sym("bulk_update", "pkg.state::StateApps::bulk_update", "pkg/state.py"),
    _sym("bulk_update", "tests.q::Helper::bulk_update", "tests/q.py"),
    _sym("combine", "pkg.query::Query::combine", "pkg/query.py"),
    _sym("combine", "pkg.tree::Q::combine", "pkg/tree.py"),
    _sym("dumps", "pkg.signing::dumps", "pkg/signing.py"),
    _sym("test_combine", "tests.q::T::test_combine", "tests/q.py"),
    *[_sym("save", f"pkg.m{i}::C{i}::save", f"pkg/m{i}.py") for i in range(4)],
]


def _name(spelling: str) -> tuple[str, ...]:
    return tuple(spelling.split("."))


def test_a_name_keeps_its_definitions_outside_tests_or_its_test_ones() -> None:
    assert named_definitions([_name("bulk_update")], _SYMBOLS, asks_tests=True) == [
        [
            ("pkg/query.py", "pkg.query::QuerySet::bulk_update"),
            ("pkg/state.py", "pkg.state::StateApps::bulk_update"),
        ]
    ]
    assert named_definitions([_name("test_combine")], _SYMBOLS, asks_tests=True) == [
        [("tests/q.py", "tests.q::T::test_combine")]
    ]


class _Named:
    """The two keyed reads of the definition leg, over `_SYMBOLS`."""

    async def symbols_named(self, org, ns, names, *, qualified, per_name):
        return [row for row in _SYMBOLS if row["name"] in names]

    async def definition_chunks(self, org, ns, model, definitions, *, scope):
        return [
            {"chunk_id": f"{path}:{name}", "path": path, "scope": name}
            for path, name in definitions
        ]


def test_a_report_that_mentions_a_test_gets_the_source_definition(monkeypatch) -> None:
    """A test word past the opening of an issue-length question asks for no tests: the
    name defined only on a test path is passed over for the next one. The same names in
    a short question, read whole, give the test's definition. A text sent as `report`
    is read for its names: what is asked for is read from the query, as the ranking
    reads it."""
    from server.code.app.search.definitions import _definition_leg

    monkeypatch.setattr(settings, "code_search_query_max_tokens", 48)

    def leg(query: str, report: str = "") -> list[str]:
        rows = asyncio.run(
            _definition_leg(
                _Named(),  # type: ignore[arg-type]
                "o",
                "n",
                "m",
                query=query,
                report=report,
                long_report=False,  # as `search()` says of these short queries
                run=True,
                work={},
                path_prefix="",
                scope=None,
            )
        )
        return [row["path"] for row in rows]

    names = "test_combine() fails and combine() drops the alias"
    assert leg(names) == ["tests/q.py"]
    report = " ".join(f"word{i}" for i in range(50))  # an issue body with no test word
    assert leg(f"{report} {names}") == ["pkg/query.py", "pkg/tree.py"]
    # a test word only the report holds asks for no tests
    query = "the alias is dropped"
    assert leg(query, f"{query}\n{names}") == ["pkg/query.py", "pkg/tree.py"]
    # one the short query holds asks for them, past the opening of the report it is cut from
    query = f"{' '.join(f'word{i}' for i in range(17))} in the test"
    assert leg(query, f"{query} {report}\n{names}") == ["tests/q.py"]


def test_a_definition_on_a_demoted_path_is_no_candidate_unless_the_query_asks_for_tests() -> None:
    names = [_name("test_combine"), _name("combine")]
    # the search ranks a test down for this query, so the name defined only there is
    # passed over for the next one
    assert named_definitions(names, _SYMBOLS, asks_tests=False) == [
        [("pkg/query.py", "pkg.query::Query::combine"), ("pkg/tree.py", "pkg.tree::Q::combine")]
    ]
    assert [name[0][0] for name in named_definitions(names, _SYMBOLS, asks_tests=True)] == [
        "tests/q.py",
        "pkg/query.py",
    ]
    # test doubles do not make a name ambiguous: one vendored definition and three
    # test classes of the same name leave the one
    rows = [
        _sym("Admin", "pkg.contrib.admin::Admin", "pkg/contrib/admin.py"),
        *[_sym("Admin", f"tests.t{i}::Admin", f"tests/t{i}.py") for i in range(3)],
    ]
    assert named_definitions([_name("Admin")], rows, asks_tests=False) == [
        [("pkg/contrib/admin.py", "pkg.contrib.admin::Admin")]
    ]
    assert named_definitions([_name("Admin")], rows, asks_tests=True) == []


def test_a_name_defined_in_too_many_places_is_dropped() -> None:
    assert named_definitions([_name("save")], _SYMBOLS, asks_tests=False) == []
    # as is one whose read stopped at its bound, whatever paths it returned
    many = [_sym("get", f"tests.t{i}::get", f"tests/t{i}.py") for i in range(_SYMBOLS_PER_NAME)]
    assert (
        named_definitions(
            [_name("get")], [*many, _sym("get", "pkg.a::get", "pkg/a.py")], asks_tests=False
        )
        == []
    )


def test_a_qualified_spelling_names_only_its_own_definition() -> None:
    assert named_definitions([_name("Query.combine")], _SYMBOLS, asks_tests=False) == [
        [("pkg/query.py", "pkg.query::Query::combine")]
    ]
    # a module path qualifies too: its dots separate like `::`
    assert named_definitions([_name("query.QuerySet.bulk_update")], _SYMBOLS, asks_tests=False) == [
        [("pkg/query.py", "pkg.query::QuerySet::bulk_update")]
    ]
    assert named_definitions([_name("signing.dumps")], _SYMBOLS, asks_tests=False) == [
        [("pkg/signing.py", "pkg.signing::dumps")]
    ]
    # the owner is matched before the bound: one `save` among many is still named
    crowd = [_sym("save", f"pkg.m{i}::C{i}::save", f"pkg/m{i}.py") for i in range(40)]
    model = _sym("save", "pkg.base::Model::save", "pkg/base.py")
    assert named_definitions([_name("Model.save")], [*crowd, model], asks_tests=False) == [
        [("pkg/base.py", "pkg.base::Model::save")]
    ]
    assert named_definitions([_name("save")], [*crowd, model], asks_tests=False) == []


def test_an_owner_the_symbol_table_does_not_record_names_nothing() -> None:
    # a module of another library: the repository's `dumps` is not `json.dumps`
    assert (
        named_definitions(
            spelled_names("json.dumps(payload) raises", 32)[0], _SYMBOLS, asks_tests=False
        )
        == []
    )
    # a variable, and a class that only inherits the member
    assert named_definitions([_name("qs.bulk_update")], _SYMBOLS, asks_tests=False) == []
    assert named_definitions([_name("SubQuery.combine")], _SYMBOLS, asks_tests=False) == []
    # the same members named alone, or behind a receiver, are read
    assert named_definitions(
        spelled_names("dumps(payload) raises", 32)[0], _SYMBOLS, asks_tests=False
    ) == [[("pkg/signing.py", "pkg.signing::dumps")]]
    assert named_definitions(
        spelled_names("self.combine() fails", 32)[0], _SYMBOLS, asks_tests=False
    ) == [[("pkg/query.py", "pkg.query::Query::combine"), ("pkg/tree.py", "pkg.tree::Q::combine")]]


def _reached(query: str, symbols: list[dict[str, Any]]) -> list[str]:
    names, pasted_calls = spelled_names(query, 32)
    found = named_definitions(names, symbols, pasted_calls=pasted_calls, asks_tests=False)
    return [d[1] for name in found for d in name]


def test_a_name_only_called_from_pasted_python_names_no_method() -> None:
    symbols = [
        _sym("len", "pkg.accessor::StringAccessor::len", "pkg/accessor.py"),
        _sym("pad_to", "pkg.report::Base::pad_to", "pkg/report.py"),
        _sym("render", "pkg.report::Base::render", "pkg/report.py"),
        _sym("dumps", "pkg.signing::dumps", "pkg/signing.py"),
        _sym("Query", "pkg.query::Query", "pkg/query.py"),
        _sym("render_all", "pkg.report::render_all", "pkg/report.py"),
        _sym("render_all", "pkg.report::Base::render_all", "pkg/report.py"),
    ]
    # `len(rows)` is the builtin: the one `len` of the repository is a method, which
    # no bare call reaches. The method called on `self`, the one the prose calls, the
    # function, the class and the function of the two `render_all` are named as before
    assert _reached(_PASTED, symbols) == [
        "pkg.report::Base::pad_to",
        "pkg.report::Base::render",
        "pkg.signing::dumps",
        "pkg.query::Query",
        "pkg.report::render_all",
    ]
    # the same call outside a Python block, or beside a spelling in the prose, names
    # the method as it did
    method = ["pkg.accessor::StringAccessor::len"]
    assert _reached("len(rows) is off by one", symbols) == method
    assert _reached("```\nlen(rows)\n```", symbols) == method
    assert _reached("`len` is off by one\n```python\nlen(rows)\n```", symbols) == method
    assert _reached("```python\nself.len()\n```", symbols) == method
    # and so does the message of an exception pasted under the code, a comment and a
    # string
    session = "```python\n>>> rows.len()\nTypeError: len() takes no arguments\n```"
    assert _reached(session, symbols) == method
    assert _reached("```python\nrows.len()  # len() must not raise\n```", symbols) == method
    assert _reached('```python\nprint("len() failed")\n```', symbols) == method
    # a function nested in another, or a class in a class, is not reached either
    nested = [
        _sym("helper", "pkg.a::outer::helper", "pkg/a.py"),
        _sym("Meta", "pkg.a::Model::Meta", "pkg/a.pyi"),
    ]
    assert _reached("```python\nhelper(Meta())\n```", nested) == []
    assert _reached("helper(Meta())", nested) == ["pkg.a::outer::helper", "pkg.a::Model::Meta"]
    # a notebook is Python too: its method is left out and its function is named
    notebook = [
        _sym("len", "nb.__notebook__::Rows::len", "nb.ipynb"),
        _sym("load", "nb.__notebook__::load", "nb.ipynb"),
    ]
    assert _reached("```python\nlen(load(path))\n```", notebook) == ["nb.__notebook__::load"]
    # a definition in another language stays: the rule reads Python's scopes
    other = [_sym("len", "pkg::Buffer::len", "src/buffer.cpp")]
    assert _reached("```python\nlen(rows)\n```", other) == ["pkg::Buffer::len"]
    # the definitions are counted before the methods are left out: a name defined in
    # too many places does not start to say where
    crowd = [
        _sym("load", "pkg.io::load", "pkg/io.py"),
        *[_sym("load", f"pkg.m{i}::C{i}::load", f"pkg/m{i}.py") for i in range(3)],
    ]
    assert _reached("```python\nload(path)\n```", crowd) == []
    assert _reached("```python\nload(path)\n```", crowd[:3]) == ["pkg.io::load"]


def test_definitions_follow_the_query_order_within_the_prefix_and_the_bound() -> None:
    names = [_name("combine"), _name("save"), _name("bulk_update")]
    assert [
        [d[1] for d in name] for name in named_definitions(names, _SYMBOLS, asks_tests=False)
    ] == [
        ["pkg.query::Query::combine", "pkg.tree::Q::combine"],
        ["pkg.query::QuerySet::bulk_update", "pkg.state::StateApps::bulk_update"],
    ]
    # under a path prefix the three-definition bound counts inside it
    assert named_definitions([_name("save")], _SYMBOLS, path_prefix="pkg/m1", asks_tests=False) == [
        [("pkg/m1.py", "pkg.m1::C1::save")]
    ]
    # the read bound is the namespace's: at it, a name is dropped whatever the prefix
    crowd = [_sym("put", f"lib.t{i}::put", f"lib/t{i}.py") for i in range(_SYMBOLS_PER_NAME - 1)]
    one = _sym("put", "pkg.a::put", "pkg/a.py")
    assert (
        named_definitions([_name("put")], [*crowd, one], path_prefix="pkg/", asks_tests=False) == []
    )
    assert named_definitions(
        [_name("put")], [*crowd[1:], one], path_prefix="pkg/", asks_tests=False
    ) == [[("pkg/a.py", "pkg.a::put")]]
    # every name the query spells is kept: a later one is served when the ones before
    # it have no chunk of their own
    wide = [_sym(f"f_{i}", f"pkg.w::f_{i}", "pkg/w.py") for i in range(_MAX_NAMES)]
    got = named_definitions([_name(f"f_{i}") for i in range(_MAX_NAMES)], wide, asks_tests=False)
    assert got == [[("pkg/w.py", f"pkg.w::f_{i}")] for i in range(_MAX_NAMES)]


# ---- the bounded read on a re-indexed table -----------------------------------------

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _reindexed(live: list[dict[str, Any]], dead: list[dict[str, Any]]) -> CodeRepo:
    """A symbol table after re-indexing and its merges: the `live` definitions, and the
    `dead` ones as the name table keeps them, one row per key whose newest version is
    a tombstone."""

    def write(rows: list[dict[str, Any]], version: int, tombstoned_at: str) -> str:
        values = ", ".join(
            f"('o', 'n', '{r.get('tier', 'treesitter')}', '{r['qualified_name']}', "
            f"'{r['symbol_id']}', '{r['name']}', '{r['path']}', '{r['kind']}', "
            f"{tombstoned_at}, {version})"
            for r in rows
        )
        return (
            "INSERT INTO loom.code_symbols (org, namespace, tier, qualified_name, symbol_id, "
            f"name, path, kind, tombstoned_at, version) VALUES {values}"
        )

    return CodeRepo(  # type: ignore[arg-type]
        LocalCH(
            ddl("code_symbols"),
            ddl("code_symbol_names"),
            view("code_symbol_names_mv"),
            write([*live, *dead], 1, "NULL"),
            *([write(dead, 2, "now()")] if dead else []),
            "OPTIMIZE TABLE loom.code_symbol_names FINAL",
        )
    )


def _key(name: str, qualified: str, path: str, symbol_id: str = "") -> dict[str, Any]:
    return {**_sym(name, qualified, path), "symbol_id": symbol_id or f"id-{qualified}"}


async def _read(repo: CodeRepo, spelling: str) -> list[dict[str, Any]]:
    """The leg's symbol read for one spelling, bare or qualified."""
    rows: list[dict[str, Any]] = await repo.symbols_named(
        "o",
        "n",
        [spelling.split(".")[-1]],
        qualified=[spelling] if "." in spelling else [],
        per_name=_SYMBOLS_PER_NAME,
    )
    return rows


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_read_bound_counts_live_definitions_not_name_table_rows() -> None:
    # 33 live definitions, five of them outside tests: the name says nothing about where
    live = [_key("helper", f"aa_tests.t{i:02d}::helper", f"tests/t{i:02d}.py") for i in range(28)]
    live += [_key("helper", f"pkg.m{i}::helper", f"pkg/m{i}.py") for i in range(5)]
    # a dead key that sorts first must not take one of the places the bound counts
    dead = [_key("helper", "aa_gone::helper", "pkg/gone.py")]
    for repo in (_reindexed(live, []), _reindexed(live, dead)):
        rows = await _read(repo, "helper")
        assert len(rows) == _SYMBOLS_PER_NAME
        assert all(r["path"] != "pkg/gone.py" for r in rows)
        assert named_definitions([_name("helper")], rows, asks_tests=False) == []


@needs_clickhouse
@pytest.mark.asyncio
async def test_dead_keys_of_a_name_do_not_hide_its_live_definition() -> None:
    # a signature change writes a new key and tombstones the old one
    combine = ("combine", "pkg.query::Query::combine", "pkg/query.py")
    dead = [_key(*combine, symbol_id=f"old-{i:02d}") for i in range(_SYMBOLS_PER_NAME)]
    repo = _reindexed([_key(*combine, symbol_id="zz-live")], dead)
    rows = await _read(repo, "combine")
    assert rows == [_sym(*combine)]
    assert named_definitions([_name("combine")], rows, asks_tests=False) == [
        [("pkg/query.py", combine[1])]
    ]


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_qualified_spelling_of_a_common_member_is_read_apart_from_the_rest() -> None:
    live = [_key("save", f"pkg.m{i:02d}::C{i:02d}::save", f"pkg/m{i:02d}.py") for i in range(40)]
    live.append(_key("save", "pkg.zz::Model::save", "pkg/zz.py"))
    repo = _reindexed(live, [])
    rows = await _read(repo, "Model.save")
    assert named_definitions([_name("Model.save")], rows, asks_tests=False) == [
        [("pkg/zz.py", "pkg.zz::Model::save")]
    ]
    # the bare name is still one that says nothing about where, with or without it
    assert named_definitions([_name("save")], rows, asks_tests=False) == []
    assert named_definitions([_name("save")], await _read(repo, "save"), asks_tests=False) == []
    # and an owner with as many definitions as the bound is dropped like a bare name
    live = [_key("save", f"pkg.m{i:02d}::Model::save", f"pkg/m{i:02d}.py") for i in range(40)]
    rows = await _read(_reindexed(live, []), "Model.save")
    assert named_definitions([_name("Model.save")], rows, asks_tests=False) == []


@needs_clickhouse
@pytest.mark.asyncio
async def test_a_definition_both_tiers_record_counts_once() -> None:
    # the compiler tier records the same two definitions under its own names and a header
    parser = [_key("combine", f"pkg.{m}::Q::combine", f"pkg/{m}.py") for m in ("query", "tree")]
    scip = [
        {**_key("combine", f"scip {m} Q#combine().", f"include/{m}.h"), "tier": "scip"}
        for m in ("query", "tree")
    ]
    rows = await _read(_reindexed([*parser, *scip], []), "combine")
    assert named_definitions([_name("combine")], rows, asks_tests=False) == [
        [("pkg/query.py", "pkg.query::Q::combine"), ("pkg/tree.py", "pkg.tree::Q::combine")]
    ]


# ---- the place in the ranking ------------------------------------------------------


def _row(cid: str, **extra: Any) -> dict[str, Any]:
    return {"chunk_id": cid, "path": f"src/{cid}.cpp", **extra}


# ---- the frames of a pasted traceback ------------------------------------------------

_REPORT = """\
combine() drops the alias

Traceback (most recent call last):
  File "/home/me/app.py", line 3, in <module>
    run()
  File "/venv/lib/python3.11/site-packages/pkg/api.py", line 12, in send
    return query.combine(other)
  File "/venv/lib/python3.11/site-packages/pkg/query.py", line 88, in combine
    return self._merge(other)
  File "/venv/lib/python3.11/site-packages/pkg/query.py", line 120, in _merge
    raise ValueError("cannot merge")
  File "/usr/lib/python3.11/json/decoder.py", line 355, in raw_decode
    raise JSONDecodeError("Expecting value", s, err.value)
ValueError: cannot merge

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/venv/lib/python3.11/site-packages/pkg/tree.py", line 7, in add
    raise
"""


def _fn(path: str, scope: str, start: int, end: int, content: str = "") -> dict[str, Any]:
    return {
        "chunk_id": f"{path}:{scope}:{start}",
        "path": path,
        "scope": scope,
        "start_line": start,
        "end_line": end,
        "content": content,
    }


_CHUNKS = [
    _fn("src/pkg/api.py", "pkg.api::send", 10, 14),
    _fn("src/pkg/query.py", "pkg.query::Query::combine", 60, 70, "return self._merge(other)"),
    _fn("src/pkg/query.py", "pkg.query::RawQuery::combine", 80, 95, "return rhs"),
    _fn("src/pkg/query.py", "pkg.query::Query::_merge", 100, 110),
    # a long function's second chunk
    _fn("src/pkg/query.py", "pkg.query::Query::_merge", 111, 130, "# … continued from def _merge"),
    _fn("src/pkg/tree.py", "pkg.tree::Node::add", 1, 9),
    _fn("src/pkg/tree.py", "pkg.tree::Q::combine", 20, 29),
]


def _framed(report: str, chunks: list[dict[str, Any]], **kw: Any) -> list[str]:
    rows = frame_definitions(_traces(report)[0], chunks, asks_tests=kw.get("asks_tests", False))
    return [row["chunk_id"] for row in rows]


def test_a_frame_path_is_tried_as_each_tail_under_each_source_root() -> None:
    assert python_frame_paths("/venv/site-packages/pkg/query.py") == [
        "venv/site-packages/pkg/query.py",
        "src/venv/site-packages/pkg/query.py",
        "lib/venv/site-packages/pkg/query.py",
        "site-packages/pkg/query.py",
        "src/site-packages/pkg/query.py",
        "lib/site-packages/pkg/query.py",
        "pkg/query.py",
        "src/pkg/query.py",
        "lib/pkg/query.py",
    ]
    # a Windows path, and a bare file name, which says nothing about where it is
    assert python_frame_paths("C:\\env\\pkg\\query.py")[-3:] == [
        "pkg/query.py",
        "src/pkg/query.py",
        "lib/pkg/query.py",
    ]
    assert python_frame_paths("query.py") == []
    # a path of any depth is read by its last parts: the candidates of a frame are bounded
    deep = python_frame_paths("/" + "d/" * 5000 + "pkg/query.py")
    assert len(deep) == 3 * (_MAX_PATH_PARTS - 1)
    assert deep[0] == "d/" * (_MAX_PATH_PARTS - 2) + "pkg/query.py"
    assert deep[-3:] == ["pkg/query.py", "src/pkg/query.py", "lib/pkg/query.py"]


def test_the_innermost_two_frames_inside_the_repository_of_the_first_traceback_are_served() -> None:
    traces, prose = _traces(_REPORT)
    # innermost first, the module-level frame left out
    assert [[f["function"] for f in trace] for trace in traces] == [
        ["raw_decode", "_merge", "combine", "send"],
        ["add"],
    ]
    # the frame outside the repository is passed over; the first chunk of a function
    # stands for it; the frame's source line picks one of the file's two `combine`
    assert _framed(_REPORT, _CHUNKS) == [
        "src/pkg/query.py:pkg.query::Query::_merge:100",
        "src/pkg/query.py:pkg.query::Query::combine:60",
    ]
    # the name lookup reads the report without its tracebacks
    assert "site-packages" not in prose and "ValueError" not in prose
    assert prose.startswith("combine() drops the alias")
    # a later traceback is read only when the first names nothing in the repository
    assert _framed(_REPORT, [_CHUNKS[-2]]) == ["src/pkg/tree.py:pkg.tree::Node::add:1"]
    assert _framed(_REPORT, []) == []


def test_a_name_the_file_defines_twice_needs_the_class_the_source_line_or_the_line_number() -> None:
    two = [
        _fn("pkg/query.py", "pkg.query::Query::combine", 60, 70, "return lhs"),
        _fn("pkg/query.py", "pkg.query::RawQuery::combine", 80, 95, "return rhs"),
    ]
    frame = 'File "/venv/site-packages/pkg/query.py", line {line}, in {name}\n    {code}\n'

    def served(line: int, name: str, code: str) -> list[str]:
        report = frame.format(line=line, name=name, code=code)
        return [
            row["scope"] for row in frame_definitions(_traces(report)[0], two, asks_tests=False)
        ]

    # the class a notebook prints with the function
    assert served(1, "RawQuery.combine", "x") == ["pkg.query::RawQuery::combine"]
    # the source line printed under the frame, whatever the line number says
    assert served(65, "combine", "return rhs") == ["pkg.query::RawQuery::combine"]
    # the line number, when one of the definitions holds it
    assert served(65, "combine", "x") == ["pkg.query::Query::combine"]
    # a number in neither is the reporter's version: the frame names nothing
    assert served(300, "combine", "x") == []
    # the module is one part of a qualified name: `query.combine` is no class's method
    assert served(65, "query.combine", "x") == []


def test_a_nested_function_frame_names_the_function_it_is_defined_in() -> None:
    from server.code.domain.extract.chunker import chunk_file
    from server.code.domain.extract.lang_python import parse_python

    source = (
        "def cached(fn):\n    def wrapper(*args):\n        return fn(*args)\n\n    return wrapper\n"
    )
    chunks = [
        _fn(c.path, c.scope, c.start_line, c.end_line, c.content)
        for c in chunk_file(parse_python("pkg/query.py", source.encode()))
        if c.kind == "function"
    ]
    # the chunker gives the nested function no chunk of its own
    assert [c["scope"] for c in chunks] == ["pkg.query::cached"]

    def served(name: str) -> list[str]:
        report = (
            f'File "/venv/site-packages/pkg/query.py", line 3, in {name}\n    return fn(*args)\n'
        )
        return [
            row["scope"] for row in frame_definitions(_traces(report)[0], chunks, asks_tests=False)
        ]

    assert served("cached.<locals>.wrapper") == ["pkg.query::cached"]
    assert served("cached.<locals>.<lambda>") == ["pkg.query::cached"]
    # printed by its bare name, a nested function names nothing; neither does a lambda
    assert served("wrapper") == [] and served("<lambda>") == []
    assert _traces('File "/v/pkg/query.py", line 3, in <lambda>\n    x\n')[0] == []
    assert _traces('File "/v/pkg/query.py", line 3, in Query.<lambda>\n    x\n')[0] == []


def test_a_property_and_its_setter_are_two_definitions_of_one_name() -> None:
    chunks = [
        _fn("pkg/query.py", "pkg.query::Query::alias", 10, 12),
        # the setter starts on the next line, and is long enough for a second chunk
        _fn("pkg/query.py", "pkg.query::Query::alias", 13, 30),
        _fn("pkg/query.py", "pkg.query::Query::alias", 31, 40, "# … continued from def alias"),
    ]
    report = 'File "/venv/site-packages/pkg/query.py", line 35, in alias\n    self._alias = value\n'
    rows = frame_definitions(_traces(report)[0], chunks, asks_tests=False)
    assert [row["start_line"] for row in rows] == [13]


def test_a_frame_is_served_as_the_chunk_that_holds_its_source_line() -> None:
    interp = "xarray.core.dataarray::DataArray::interp"
    # a function over the chunk size: its signature and docstring, then its body
    chunks = [
        _fn("xarray/core/dataarray.py", interp, 2262, 2336, "def interp(self, coords=None):"),
        _fn("xarray/core/dataarray.py", interp, 2337, 2392, f"{_CONTINUED}def interp\nExamples"),
        _fn(
            "xarray/core/dataarray.py",
            interp,
            2393,
            2421,
            f"{_CONTINUED}def interp\nraise TypeError(",
        ),
        _fn(
            "xarray/core/dataarray.py",
            interp,
            2422,
            2440,
            f"{_CONTINUED}def interp\nraise TypeError(",
        ),
    ]
    path = "/env/lib/python3.12/site-packages/xarray/core/dataarray.py"

    def served(line: int, source: str) -> list[int]:
        report = f'File "{path}", line {line}, in interp\n    {source}\n'
        rows = frame_definitions(_traces(report)[0], chunks, asks_tests=False)
        return [row["start_line"] for row in rows]

    # the printed source line says which chunk, and the line number which of two that hold it
    assert served(2390, "Examples") == [2337]
    assert served(2411, "raise TypeError(") == [2393]
    assert served(2430, "raise TypeError(") == [2422]
    # a line number of another version picks none: the first that holds the source line
    assert served(9000, "raise TypeError(") == [2393]
    # no chunk holds the line, or the frame prints none: the first chunk stands for the function
    assert served(2411, "return ds.interp(coords)") == [2262]
    report = f'File "{path}", line 2411, in interp\n'
    rows = frame_definitions(_traces(report)[0], chunks, asks_tests=False)
    assert [row["start_line"] for row in rows] == [2262]


def test_a_long_python_function_is_chunked_with_the_marker_the_leg_reads() -> None:
    from server.code.domain.extract.chunker import chunk_file
    from server.code.domain.extract.lang_python import parse_python

    body = "".join(f"    total_{i} = compute(value_{i}, other_{i})\n" for i in range(60))
    parsed = parse_python("pkg/long.py", f"def long_one():\n{body}".encode())
    pieces = [c for c in chunk_file(parsed, max_chars=900) if c.kind == "function"]
    assert len(pieces) > 1 and not pieces[0].content.startswith(_CONTINUED)
    assert all(c.content.startswith(_CONTINUED) for c in pieces[1:])


def test_a_read_that_stops_at_its_bound_drops_the_definition_it_cut() -> None:
    from server.code.app.search.definitions import _frame_leg

    class _Full:
        async def function_chunks_in_files(self, org, ns, model, paths, names, *, limit, scope):
            head = [_fn("pkg/a.py", "pkg.a::f", n, n) for n in range(1, limit)]
            return [*head, _fn("pkg/query.py", "pkg.query::Query::combine", 60, 70)]

    report = 'File "/v/pkg/query.py", line 65, in combine\n    return rhs\n'
    rows = asyncio.run(
        _frame_leg(
            _Full(),  # type: ignore[arg-type]
            "o",
            "n",
            "m",
            _traces(report)[0],
            asks_tests=False,
            path_prefix="",
            scope=None,
        )
    )
    assert rows == []


class _OneField:
    """A client that refuses a parameter longer than one HTTP form field, as the server
    does, and answers the frame read from `rows`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.paths: list[list[str]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        for name, value in params.items():
            assert len(format_bind_value(value).encode()) <= 128 * 1024, name
        self.paths.append(params["paths"])
        found = [
            row
            for row in self.rows
            if row["path"] in params["paths"]
            and row["scope"].rsplit("::", 1)[-1] in params["names"]
        ]
        return sorted(found, key=lambda row: row["path"])[: params["limit"]]


def test_a_long_traceback_reads_its_frame_files_in_statements_one_parameter_carries() -> None:
    from server.code.app.search.definitions import _frame_leg

    deep = "/home/reporter/.virtualenvs/project-env/lib/python3.11/site-packages"
    deep += "/package_name/subpackage/internal/handlers"
    last = _MAX_FRAMES - 1
    report = "Traceback (most recent call last):\n" + "".join(
        f'  File "{deep}/module_{i:03d}.py", line {i + 1}, in handle_{i}\n    go()\n'
        for i in range(_MAX_FRAMES)
    )
    traces, _ = _traces(report)
    wanted = sorted({path for f in traces[0] for path in python_frame_paths(f["path"])})
    assert len(format_bind_value(wanted).encode()) > 128 * 1024
    # the outermost frame's file sorts into the first statement, the innermost's into the last
    rows = [
        _fn("handlers/module_000.py", "handlers.module_000::handle_0", 1, 9),
        _fn(
            f"src/handlers/module_{last:03d}.py", f"handlers.module_{last:03d}::handle_{last}", 1, 9
        ),
    ]
    ch = _OneField(rows)
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    served = asyncio.run(
        _frame_leg(repo, "o", "n", "m", traces, asks_tests=False, path_prefix="", scope=None)
    )
    assert [row["path"] for row in served] == [rows[1]["path"], rows[0]["path"]]
    # every candidate is read once, each statement's list within one field
    assert len(ch.paths) > 1 and sorted(path for batch in ch.paths for path in batch) == wanted
    assert all(len(format_bind_value(batch).encode()) <= FIELD_BYTES for batch in ch.paths)
    assert not any(rows[0]["path"] in batch and rows[1]["path"] in batch for batch in ch.paths)
    # the bound is on the read, not on a statement: the first rows in path order
    names = [f"handle_{i}" for i in range(_MAX_FRAMES)]
    first = asyncio.run(repo.function_chunks_in_files("o", "n", "m", wanted, names, limit=1))
    assert [row["path"] for row in first] == [rows[0]["path"]]
    # a list that fits one parameter is one statement
    ch.paths.clear()
    asyncio.run(repo.function_chunks_in_files("o", "n", "m", wanted[:40], names, limit=9))
    assert ch.paths == [wanted[:40]]


def test_the_frames_looked_up_are_bounded_from_the_innermost_of_the_first_traceback() -> None:
    def frames(n: int) -> str:
        return "Traceback (most recent call last):\n" + "".join(
            f'  File "/v/pkg/m.py", line {i}, in f{i}\n    go()\n' for i in range(n)
        )

    traces, _ = _traces(frames(_MAX_FRAMES + 6) + frames(3))
    # the first traceback's innermost frames fill the bound; the second is not read
    assert [len(trace) for trace in traces] == [_MAX_FRAMES]
    assert traces[0][0]["function"] == f"f{_MAX_FRAMES + 5}"
    traces, _ = _traces(frames(_MAX_FRAMES - 2) + frames(3))
    assert [len(trace) for trace in traces] == [_MAX_FRAMES - 2, 2]


def test_every_frame_of_a_traceback_is_read_however_deep_the_repository_frame_is() -> None:
    library = "".join(
        f'  File "/usr/lib/python3.11/http/client.py", line {n}, in step{n}\n    go()\n'
        for n in range(1, 13)
    )
    report = (
        "Traceback (most recent call last):\n"
        '  File "/venv/site-packages/pkg/api.py", line 12, in send\n    return call()\n' + library
    )
    assert _framed(report, _CHUNKS) == ["src/pkg/api.py:pkg.api::send:10"]


def test_a_frame_on_a_test_path_is_served_only_when_the_query_asks_for_tests() -> None:
    report = 'File "/repo/tests/test_query.py", line 4, in test_combine\n    q.combine()\n'
    chunks = [_fn("tests/test_query.py", "tests.test_query::test_combine", 1, 9)]
    assert _framed(report, chunks) == []
    assert _framed(report, chunks, asks_tests=True) == [
        "tests/test_query.py:tests.test_query::test_combine:1"
    ]


class _Framed:
    """The leg's reads for `_REPORT`, over `_CHUNKS`."""

    def __init__(self, *, fail: str = "") -> None:
        self.fail = fail
        self.paths: list[str] = []
        self.names: list[str] = []
        self.spelled: list[str] = []

    async def function_chunks_in_files(self, org, ns, model, paths, names, *, limit, scope):
        if self.fail == "frame":
            raise RuntimeError("read failed")
        self.paths, self.names = paths, names
        return _CHUNKS

    async def symbols_named(self, org, ns, names, *, qualified, per_name):
        if self.fail == "name":
            raise RuntimeError("read failed")
        self.spelled = names
        return [
            {
                "name": c["scope"].rsplit("::", 1)[-1],
                "qualified_name": c["scope"],
                "path": c["path"],
                "kind": "function",
            }
            for c in _CHUNKS
            if c["scope"].rsplit("::", 1)[-1] in names and not c["content"].startswith("# …")
        ]

    async def definition_chunks(self, org, ns, model, definitions, *, scope):
        return [c for c in _CHUNKS if (c["path"], c["scope"]) in definitions]


def _framed_leg(
    repo: _Framed | _Defined, query: str = _REPORT, *, long_report: bool = False
) -> tuple[list[str], dict[str, int]]:
    from server.code.app.search.definitions import _definition_leg

    work: dict[str, int] = {}
    rows = asyncio.run(
        _definition_leg(
            repo,  # type: ignore[arg-type]
            "o",
            "n",
            "m",
            query=query,
            long_report=long_report,
            run=True,
            work=work,
            path_prefix="",
            scope=None,
        )
    )
    return [row["scope"] for row in rows], work


def test_frames_and_the_spelled_name_share_the_places_after_the_first_unit() -> None:
    repo = _Framed()
    served, work = _framed_leg(repo)
    # two frames, then the definitions of the name the prose spells that no frame
    # served, up to three places: `combine` has three, one of them a frame's
    assert served == [
        "pkg.query::Query::_merge",
        "pkg.query::Query::combine",
        "pkg.query::RawQuery::combine",
    ]
    assert work == {"frame_definitions": 2, "named_definitions": 1}
    # the frames are read by the tails of their paths and their bare names
    assert "src/pkg/query.py" in repo.paths and "pkg/api.py" in repo.paths
    assert set(repo.names) == {"raw_decode", "_merge", "combine", "send", "add"}
    # the name is read from the prose: no frame function, no exception class
    assert repo.spelled == ["combine"]


def test_one_lookup_failing_leaves_the_other_served() -> None:
    # and counts the failure, which makes the answer partial
    assert _framed_leg(_Framed(fail="name")) == (
        ["pkg.query::Query::_merge", "pkg.query::Query::combine"],
        {"frame_definitions": 2, "definition_leg_failed": 1},
    )
    served, work = _framed_leg(_Framed(fail="frame"))
    assert work == {"named_definitions": 3, "definition_leg_failed": 1}
    assert sorted(served) == [
        "pkg.query::Query::combine",
        "pkg.query::RawQuery::combine",
        "pkg.tree::Q::combine",
    ]


def test_a_traceback_whose_frames_resolve_to_nothing_adds_no_name_of_its_own() -> None:
    class _Unresolved(_Framed):
        async def function_chunks_in_files(self, org, ns, model, paths, names, *, limit, scope):
            return []

    repo = _Unresolved()
    served, work = _framed_leg(repo)
    # the name the prose spells is served as without a traceback; `_merge` and `send`,
    # which the traceback spells and the index defines, are not looked up
    assert sorted(served) == [
        "pkg.query::Query::combine",
        "pkg.query::RawQuery::combine",
        "pkg.tree::Q::combine",
    ]
    assert work == {"named_definitions": 3}
    assert repo.spelled == ["combine"]
    # a report that is only its traceback names nothing: no name is read
    repo = _Unresolved()
    assert _framed_leg(repo, _REPORT.partition("\n\n")[2]) == ([], {})
    assert repo.spelled == []


class _Defined:
    """The leg's reads over definitions given as `(path, qualified name)`, each a
    function unless `kinds` names its symbol kind."""

    def __init__(self, *definitions: tuple[str, str], kinds: dict[str, str] | None = None) -> None:
        self.rows = [
            {
                "chunk_id": f"{path}:{name}",
                "path": path,
                "scope": name,
                "name": name.replace(".", "::").rsplit("::", 1)[-1],
                "qualified_name": name,
                "kind": (kinds or {}).get(name, "function"),
                "content": "",
            }
            for path, name in definitions
        ]

    async def function_chunks_in_files(self, org, ns, model, paths, names, *, limit, scope):
        return []

    async def symbols_named(self, org, ns, names, *, qualified, per_name):
        return [row for row in self.rows if row["name"] in names]

    async def definition_chunks(self, org, ns, model, definitions, *, scope):
        return [row for row in self.rows if (row["path"], row["scope"]) in definitions]


def test_a_name_spelled_with_its_owner_is_served_before_the_first_other_name() -> None:
    def served(repo: _Defined, report: str) -> list[str]:
        return [scope.split("::", 1)[1] for scope in _framed_leg(repo, report)[0]]

    # the reproduction calls `union()` first; the report says where the fault is, with its owner
    django = _Defined(
        ("django/db/models/query.py", "django.db.models.query::QuerySet::union"),
        ("django/db/models/sql/query.py", "django.db.models.sql.query::Query::clone"),
        ("django/db/models/sql/query.py", "django.db.models.sql.query::Query::add_select_col"),
    )
    report = (
        "On a combined query (e.g. `union()`) evaluating one queryset breaks its clones. "
        "The cause appears to be that `Query.clone()` doesn't copy the dict, while "
        "`Query.add_select_col()` mutates it in place."
    )
    assert served(django, report) == ["Query::clone", "Query::add_select_col", "QuerySet::union"]
    pytest_repo = _Defined(
        ("src/_pytest/nodeid.py", "src._pytest.nodeid::NodeId::child"),
        ("src/_pytest/fixtures.py", "src._pytest.fixtures::FixtureDef::execute"),
    )
    report = "def child(parent): ...\nThe new registration guard in `FixtureDef.execute` checks the scope."
    assert served(pytest_repo, report) == ["FixtureDef::execute", "NodeId::child"]
    # one bare name, the first that has a definition: the second is not served
    variants = "JumpStartInstanceTypeVariants::from_describe_hub_content_response"
    sagemaker = _Defined(
        (
            "sagemaker-core/src/sagemaker/core/jumpstart/types.py",
            f"sagemaker.core.jumpstart.types::{variants}",
        ),
        (
            "sagemaker-core/src/sagemaker/core/common_utils.py",
            "sagemaker.core.common_utils::walk_and_apply_json",
        ),
        (
            "sagemaker-core/src/sagemaker/core/jumpstart/hub/parser_utils.py",
            "sagemaker.core.jumpstart.hub.parser_utils::walk_and_apply_json",
        ),
        (
            "sagemaker-core/src/sagemaker/core/common_utils.py",
            "sagemaker.core.common_utils::camel_to_snake",
        ),
    )
    report = (
        "The defect is in `JumpStartInstanceTypeVariants.from_describe_hub_content_response`, "
        "which applies `walk_and_apply_json(response, camel_to_snake)` to the whole document."
    )
    assert served(sagemaker, report) == [variants, "walk_and_apply_json", "walk_and_apply_json"]
    # a definition spelled both ways, with its owner and as the first bare name, takes one place
    astropy = _Defined(
        ("astropy/io/fits/card.py", "astropy.io.fits.card::Card::_format_image"),
        ("astropy/io/fits/card.py", "astropy.io.fits.card::_format_float"),
    )
    report = "`_format_float` is called by `_format_image`: see astropy.io.fits.card._format_float(value)."
    assert served(astropy, report) == ["_format_float"]


def test_a_builtin_called_in_a_pasted_reproducer_takes_no_place() -> None:
    repo = _Defined(
        ("pkg/accessor.py", "pkg.accessor::StringAccessor::len"),
        ("pkg/concat.py", "pkg.concat::concat"),
    )
    reproducer = "rows = concat([a, b])\nprint(len(rows.data))\n"
    # the reproducer's `len` is not the accessor's method, and the function it calls
    # is the first name with a definition
    report = f"Concatenating runs out of memory.\n\n```python\n{reproducer}```\n"
    assert _framed_leg(repo, report) == (["pkg.concat::concat"], {"named_definitions": 1})
    # with no other name defined, the leg serves nothing in the method's place
    only = _Defined(("pkg/accessor.py", "pkg.accessor::StringAccessor::len"))
    assert _framed_leg(only, report) == ([], {})
    # the same lines outside a Python block are read as before
    assert _framed_leg(only, f"Concatenating runs out of memory.\n{reproducer}") == (
        ["pkg.accessor::StringAccessor::len"],
        {"named_definitions": 1},
    )


def test_a_long_report_places_no_class_for_a_name_written_without_an_owner() -> None:
    repo = _Defined(
        ("pkg/core/dataset.py", "pkg.core.dataset::Dataset"),
        ("pkg/core/dataset.py", "pkg.core.dataset::Dataset::interp"),
        ("pkg/backends/store.py", "pkg.backends.store::encode_variable"),
        ("pkg/timing.py", "pkg.timing::Timer"),
        ("pkg/compat.py", "pkg.compat::Timer"),
        kinds={"pkg.core.dataset::Dataset": "class", "pkg.timing::Timer": "class"},
    )

    def served(text: str, *, long_report: bool = True) -> list[str]:
        return _framed_leg(repo, text, long_report=long_report)[0]

    report = "Writing a `Dataset` with a string variable fails in encode_variable()."
    # the report names the class as a noun: the function it names next takes the place
    assert served(report) == ["pkg.backends.store::encode_variable"]
    # as it does when the report only constructs the class in a pasted block
    pasted = "```python\nds = Dataset()\n```\nThat fails in encode_variable()."
    assert served(pasted) == ["pkg.backends.store::encode_variable"]
    # with no function named, the leg serves nothing in the class's place
    mention = "Writing a `Dataset` with a string variable fails."
    assert _framed_leg(repo, mention, long_report=True) == ([], {})
    # a name two files define, one of them as a class, keeps its function
    assert served("A `Timer` started twice reports a negative time.") == ["pkg.compat::Timer"]
    # a class spelled with an owner, and a member spelled with its class, are placed
    assert served("`dataset.Dataset` loses its encoding in `Dataset.interp`.") == [
        "pkg.core.dataset::Dataset",
        "pkg.core.dataset::Dataset::interp",
    ]
    # any other text gets the class it names
    assert served(report, long_report=False) == ["pkg.core.dataset::Dataset"]
    assert served(pasted, long_report=False) == ["pkg.core.dataset::Dataset"]
    assert served("A `Timer` started twice reports a negative time.", long_report=False) == [
        "pkg.compat::Timer",
        "pkg.timing::Timer",
    ]


def test_a_class_counts_among_the_definitions_of_a_name_before_a_long_report_drops_it() -> None:
    repo = _Defined(
        ("pkg/timing.py", "pkg.timing::Timer"),
        ("pkg/compat.py", "pkg.compat::Timer"),
        ("pkg/legacy.py", "pkg.legacy::Timer"),
        ("pkg/shim.py", "pkg.shim::Timer"),
        ("pkg/timing.py", "pkg.timing::stop_timer"),
        kinds={"pkg.timing::Timer": "class"},
    )
    text = "A `Timer` started twice reports a negative time in stop_timer()."
    # four definitions say nothing about where, and the three that are functions do
    # not start to once the class is set aside: the name stays dropped
    assert _framed_leg(repo, text, long_report=True)[0] == ["pkg.timing::stop_timer"]
    assert _framed_leg(repo, text, long_report=False)[0] == ["pkg.timing::stop_timer"]


def test_a_long_report_places_a_constant_and_a_macro_but_no_struct_and_no_constructor() -> None:
    repo = _Defined(
        ("src/retry.ts", "src.retry::DEFAULT_RETRY_OPTIONS"),
        ("src/log.rs", "crate::log::my_macro"),
        ("src/Storages/StorageS3Queue.h", "DB::StorageS3Queue"),
        ("src/Storages/StorageS3Queue.cpp", "DB::StorageS3Queue::StorageS3Queue"),
        ("src/Storages/StorageS3Queue.cpp", "DB::StorageS3Queue::processFiles"),
        ("app/Store.java", "app.Store::Outer.Queue"),
        ("app/Store.java", "app.Store::Outer.Queue.Queue"),
        ("app/Store.java", "app.Store::Outer.Queue.drain"),
        ("quota/limiter.go", "quota.quota::Limiter"),
        ("quota/limiter.go", "quota.quota::Limiter::Allow"),
        kinds={
            "src.retry::DEFAULT_RETRY_OPTIONS": "const",
            "crate::log::my_macro": "macro",
            "DB::StorageS3Queue": "class",
            "app.Store::Outer.Queue": "class",
            "quota.quota::Limiter": "struct",
        },
    )

    def served(text: str, *, long_report: bool = True) -> list[str]:
        return _framed_leg(repo, text, long_report=long_report)[0]

    # a constant and a macro are chunked as skeletons, and that chunk is the definition
    assert served("DEFAULT_RETRY_OPTIONS is too aggressive.") == [
        "src.retry::DEFAULT_RETRY_OPTIONS"
    ]
    assert served("my_macro! expands twice.") == ["crate::log::my_macro"]
    # a constructor is a function named after its class: the same word reaches it
    table = "A StorageS3Queue table loses rows in processFiles()."
    assert served(table) == ["DB::StorageS3Queue::processFiles"]
    assert served("A `Queue` loses rows in drain().") == ["app.Store::Outer.Queue.drain"]
    # a struct is the class of its language
    limiter = "A `Limiter` with no burst blocks in Allow()."
    assert served(limiter) == ["quota.quota::Limiter::Allow"]
    assert served(limiter, long_report=False) == ["quota.quota::Limiter"]
    assert served(table, long_report=False) == [
        "DB::StorageS3Queue::StorageS3Queue",
        "DB::StorageS3Queue",
    ]


def _parsed(sources: dict[str, str]) -> _Defined:
    """The leg's reads over the symbols the parser writes for `sources`, by path: the
    TypeScript parser for a `.ts` file, the C++ parser for any other."""
    symbols = [
        (path, symbol)
        for path, text in sources.items()
        for symbol in (parse_typescript if path.endswith(".ts") else parse_cpp)(
            path, text.encode()
        ).symbols
    ]
    repo = _Defined(*((path, symbol.qualified_name) for path, symbol in symbols))
    for row, (_, symbol) in zip(repo.rows, symbols, strict=True):
        row["name"], row["kind"] = symbol.name, symbol.kind
    return repo


def test_a_long_report_places_no_constructor_of_a_class_template() -> None:
    # a member defined outside its class template keeps the template argument list in
    # its owner, and one of a partial specialisation a nested list
    repo = _parsed(
        {
            "src/Quota.h": "#include <vector>\nnamespace DB {\n"
            "template <typename T> struct Quota { Quota(); int limit(); };\n"
            "template <typename T> Quota<T>::Quota() {}\n"
            "template <typename T> int Quota<T>::limit() { return 1; }\n"
            "template <typename T> struct Quota<std::vector<T>> { Quota(); };\n"
            "template <typename T> Quota<std::vector<T>>::Quota() {}\n"
            "}\n"
        }
    )
    text = "A `Quota` is wrong in limit()."
    assert _framed_leg(repo, text, long_report=True)[0] == ["DB::Quota<T>::limit"]
    assert sorted(_framed_leg(repo, text, long_report=False)[0]) == [
        "DB::Quota",
        "DB::Quota<T>::Quota",
        "DB::Quota<std::vector<T>>::Quota",
    ]


def test_a_long_report_places_no_constructor_of_a_class_nested_in_a_specialisation() -> None:
    # the class has the argument list of the specialisation in its own qualified name
    nested = _parsed(
        {
            "src/Outer.h": "template <typename T> struct Outer;\ntemplate <> struct Outer<int> {\n"
            "  struct Inner {\n    Inner() {}\n    int get() { return 1; }\n  };\n};\n"
        }
    )
    text = "An `Inner` is wrong in get()."
    assert _framed_leg(nested, text, long_report=True)[0] == ["Outer<int>::Inner::get"]


def test_a_long_report_places_no_constructor_defined_under_using_namespace() -> None:
    # the file opens the namespace of the class, so the owner of each member is the
    # class without it
    repo = _parsed(
        {
            "src/Quota.h": "namespace DB { class Quota { public: Quota(int); int limit(); }; }\n",
            "src/Quota.cpp": '#include "Quota.h"\nusing namespace DB;\n'
            "Quota::Quota(int) {}\nint Quota::limit() { return 1; }\n",
        }
    )
    text = "A `Quota` is wrong in limit()."
    assert _framed_leg(repo, text, long_report=True)[0] == ["Quota::limit"]
    assert sorted(_framed_leg(repo, text, long_report=False)[0]) == ["DB::Quota", "Quota::Quota"]
    # with the outer of two namespaces opened, the owner keeps the inner one
    inner = _parsed(
        {
            "src/Quota.h": "namespace DB { namespace Access {\n"
            "class Quota { public: Quota(int); int limit(); };\n} }\n",
            "src/Quota.cpp": '#include "Quota.h"\nusing namespace DB;\n'
            "Access::Quota::Quota(int) {}\nint Access::Quota::limit() { return 1; }\n",
        }
    )
    assert _framed_leg(inner, text, long_report=True)[0] == ["Access::Quota::limit"]


def test_template_argument_lists_are_removed_and_a_sign_with_no_partner_stays() -> None:
    from server.code.app.search.definitions import _untemplated

    assert _untemplated("DB::Quota<std::vector<T>>::Quota") == "DB::Quota::Quota"
    # a `<` or `>` with no partner is no list
    assert _untemplated("Quota<T>::operator<") == "Quota::operator<"
    assert _untemplated("a>b<c") == "a>b<c"
    assert _untemplated("Q<" * 50 + "int" + ">" * 50 + "::Quota") == "Q::Quota"


def test_a_long_report_places_a_function_named_as_a_class_under_no_owner_or_another() -> None:
    others = _Defined(
        ("src/Quota.h", "DB::Quota"),
        ("src/make.cpp", "Quota"),
        ("pkg/Quota.py", "pkg.Quota::Quota"),
        kinds={"DB::Quota": "class"},
    )
    assert sorted(_framed_leg(others, "A `Quota` is wrong.", long_report=True)[0]) == [
        "Quota",
        "pkg.Quota::Quota",
    ]
    # an owner that ends the class's name inside one of its parts is another owner
    inside = _Defined(
        ("src/Quota.h", "DB::Quota"), ("src/b.cpp", "B::Quota::Quota"), kinds={"DB::Quota": "class"}
    )
    assert _framed_leg(inside, "A `Quota` is wrong.", long_report=True)[0] == ["B::Quota::Quota"]


def test_a_long_report_places_an_interface_named_after_its_file() -> None:
    # it is spelled as a constructor of the struct and is no function
    typed = _parsed(
        {
            "src/Quota.h": "namespace DB { struct Quota {}; }\n",
            "Quota.ts": "export interface Quota {\n  limit: number;\n  window: number;\n}\n",
        }
    )
    assert _framed_leg(typed, "A `Quota` is wrong.", long_report=True)[0] == ["Quota::Quota"]


def test_a_long_report_places_no_java_record_and_no_constructor_of_it() -> None:
    # the rows the Java parser writes for `record Point(int x, int y)` and a constructor
    repo = _Defined(
        ("app/Point.java", "app.Point::Point"),
        ("app/Point.java", "app.Point::Point.Point"),
        ("app/Point.java", "app.Point::Point.len"),
        kinds={"app.Point::Point": "record"},
    )
    text = "A `Point` is wrong in len()."
    # a record is a type the report names as a noun, like a class of the same shape
    assert _framed_leg(repo, text, long_report=True)[0] == ["app.Point::Point.len"]
    assert _framed_leg(repo, text, long_report=False)[0] == [
        "app.Point::Point",
        "app.Point::Point.Point",
    ]


def test_a_long_report_places_no_struct_whose_chunk_is_a_function_chunk() -> None:
    class _Schema(_Defined):
        # the rows of `message Quota`: the symbols of a proto, Thrift or GraphQL file
        # are cut as function chunks, those of a FlatBuffers or Prisma file as skeletons
        async def definition_chunks(self, org, ns, model, definitions, *, scope):
            rows = await super().definition_chunks(org, ns, model, definitions, scope=scope)
            return [{**row, "kind": "function"} for row in rows]

    repo = _Schema(
        ("api/quota.proto", "api.quota::Quota"),
        ("api/check.py", "api.check::check_quota"),
        kinds={"api.quota::Quota": "struct"},
    )
    text = "A `Quota` with no limit is rejected in check_quota()."
    # a noun is read from the kind of its symbol, whatever kind its chunk has
    assert _framed_leg(repo, text, long_report=True)[0] == ["api.check::check_quota"]
    assert _framed_leg(repo, text, long_report=False)[0] == ["api.quota::Quota"]


def _unit(cid: str, score: float) -> CodeUnit:
    return CodeUnit(unit_id=cid, path=f"src/{cid}.cpp", score=score, via="lexical")


def _placed(ranked: list[CodeUnit], rows: list[dict[str, Any]]) -> list[tuple[str, float]]:
    held = _held_definitions(rows, ranked)
    return [(u.unit_id, u.score) for u in _place_definitions(ranked, held, rows)]


def test_a_named_definition_is_served_after_the_first_unit_at_its_score() -> None:
    ranked = [_unit("a", 0.03), _unit("b", 0.02), _unit("c", 0.01), _unit("d", 0.001)]
    assert _place_definitions(ranked, [], []) is ranked
    # one the ranking holds far down rises to second place, level with the first unit
    assert _placed(ranked, [_row("d")]) == [("a", 0.03), ("d", 0.03), ("b", 0.02), ("c", 0.01)]
    # one no other leg found enters there too
    assert _placed(ranked, [_row("x")])[:3] == [("a", 0.03), ("x", 0.03), ("b", 0.02)]
    # a definition that is first stays first, and nothing else moves
    assert _placed(ranked, [_row("a")]) == [(u.unit_id, u.score) for u in ranked]
    # the definitions of one name: those the ranking holds in its order, then the others
    assert [cid for cid, _ in _placed(ranked, [_row("x"), _row("d"), _row("c")])] == [
        "a",
        "c",
        "d",
        "x",
        "b",
    ]


def test_a_unit_only_the_definition_leg_found_says_so() -> None:
    held = _held_definitions([_row("a"), _row("d")], [_unit("a", 0.03)])
    assert [(u.unit_id, u.via) for u in held] == [("d", "definition")]


# ---- the literals a query marks as code ----------------------------------------------


def test_a_marked_hyphenated_token_or_a_long_option_is_a_literal() -> None:
    assert marked_literals("the `unnecessary-lambda` message is wrong", 8) == ["unnecessary-lambda"]
    assert marked_literals("raises \"too-many-branches\" and 'line-too-long'", 8) == [
        "too-many-branches",
        "line-too-long",
    ]
    # a quote after a letter is a string of pasted code
    assert marked_literals('headers[b"content-type"]', 8) == ["content-type"]
    # a long option is read as the code that reads it spells it, and as spelled only
    # where the text also quotes its name
    assert marked_literals("tool --jobs=4 --known-third-party=re src/", 8) == ["known_third_party"]
    assert marked_literals("`--dry-run` does nothing", 8) == ["dry_run"]
    assert marked_literals("`output-format` is ignored: --output-format=text", 8) == [
        "output-format",
        "output_format",
    ]
    # in reading order, once each, up to the limit
    text = "`line-too-long`, --dry-run, 'line-too-long' and `too-many-branches`"
    assert marked_literals(text, 8) == ["line-too-long", "dry_run", "too-many-branches"]
    assert marked_literals(text, 2) == ["line-too-long", "dry_run"]
    # up to the longest an id is: a longer token is bound into no statement
    longest = "a-" + "b" * (_MAX_LITERAL_CHARS - 2)
    assert marked_literals(f"`{longest}` '{longest}b' --{longest}b", 8) == [longest]


@pytest.mark.parametrize(
    "text",
    [
        "`data_var` and `__exact`",  # underscores alone: a name
        '`np.dtypes.StringDType` and "4.1.0-dev0"',  # a dot
        "`2024-01-15` and `1-2-3456`",  # digits alone, or opening with one
        "unnecessary-lambda in the title, (unnecessary-lambda) in the output",  # not marked
        "a well-known issue: don't re-run it, it's read-only",  # apostrophes are no quotes
        "the 'don't-care' state and the 'o'clock-ish' one",  # nor is one inside a word
        "`utf-8` and 'en-US'",  # short
        f"`{'-'.join(['word'] * 20)}`",  # longer than an id: a generated key
        "tool --verbose --jobs=4",  # a long option of one word is a plain word
        "| a |\n|---|\n--- a/some-file.py\n-- not-an-option",  # a rule, a diff header, a dash
    ],
)
def test_a_token_without_a_hyphen_or_a_mark_is_no_literal(text: str) -> None:
    assert marked_literals(text, 8) == []


def test_a_literal_is_matched_as_a_whole_token() -> None:
    def holds(content: str, literal: str = "unnecessary-lambda") -> bool:
        return bool(re.search(whole_literal_pattern(literal), content))

    assert holds('self.add_message("unnecessary-lambda", node=node)')
    assert holds("unnecessary-lambda") and holds("# emits unnecessary-lambda\n")
    # a hyphen is a character of the token: a longer id is another id
    assert not holds('"unnecessary-lambda-assignment"')
    assert not holds('"no-unnecessary-lambda"') and not holds("unnecessary-lambda_x")
    assert holds("known_third_party=config.known_third_party", "known_third_party")
    assert not holds("known_third_party_x = 1", "known_third_party")


def _chunk(path: str, scope: str, start: int, content: str, **columns: Any) -> str:
    """The insert of one chunk of the namespace the literal read is asked for."""
    row = {"org": "o", "namespace": "n", "embedding_model": "m", "kind": "function", **columns}
    row |= {"path": path, "scope": scope, "start_line": start, "end_line": start + 9}
    row |= {"chunk_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{path}:{scope}:{start}"))}
    values = ", ".join(f"'{value}'" for value in row.values())
    return (
        f"INSERT INTO loom.code_chunks ({', '.join(row)}, content, embedding) "
        f"VALUES ({values}, $${content}$$, arrayResize([0.1], 3072, 0.1))"
    )


_EMITS = 'self.add_message("unnecessary-lambda", node=node)'
_INDEXED = [
    _chunk("pkg/base.py", "pkg.base::Checker::visit_lambda", 532, _EMITS),
    # the table that declares the id, in a class body and at module level
    _chunk("pkg/base.py", "pkg.base::Checker", 115, _EMITS, kind="class_skeleton"),
    _chunk("pkg/base.py", "", 100, _EMITS, kind="other"),
    # a longer id and a chunk of another namespace
    _chunk("pkg/other.py", "pkg.other::check", 10, '"unnecessary-lambda-assignment"'),
    _chunk("pkg/else.py", "pkg.else::visit", 1, _EMITS, namespace="other"),
    # tests, under a test directory and beside their source, and vendored code
    _chunk("tests/test_base.py", "tests.test_base::test_it", 1, _EMITS),
    _chunk("pkg/base_test.go", "pkg::TestVisit", 1, _EMITS),
    _chunk("pkg/base.test.ts", "visits", 1, _EMITS),
    _chunk("contrib/lint/base.py", "lint.base::visit", 1, _EMITS),
    # a function that was deleted: its last version is the tombstone
    _chunk("pkg/gone.py", "pkg.gone::visit", 1, _EMITS, version=1),
    _chunk("pkg/gone.py", "pkg.gone::visit", 1, _EMITS, version=2, tombstoned_at="2000-01-01"),
    _chunk("pkg/imports.py", "pkg.imports::Imports::__init__", 447, "x = config.known_third_party"),
    _chunk("pkg/imports.py", "pkg.imports::Imports::other", 500, "known_third_party_x = 1"),
    # one function that holds both literals
    _chunk("pkg/zz.py", "pkg.zz::both", 1, "known_third_party = 'unnecessary-lambda'"),
]


@needs_clickhouse
@pytest.mark.asyncio
async def test_the_literal_read_returns_the_functions_that_hold_a_whole_literal() -> None:
    repo = CodeRepo(  # type: ignore[arg-type]
        LocalCH("SET enable_quantized_codec = 1", ddl("code_chunks"), *_INDEXED)
    )
    literals = ["unnecessary-lambda", "known_third_party"]

    async def read(per_literal: int = 8, **kw: Any) -> list[tuple[str, str]]:
        rows = await repo.literal_function_chunks(
            "o", "n", "m", literals, per_literal=per_literal, **kw
        )
        assert all(row["kind"] == "function" and row["content"] for row in rows)
        return [(row["literal"], row["scope"]) for row in rows]

    assert await read() == [
        ("unnecessary-lambda", "pkg.base::Checker::visit_lambda"),
        ("unnecessary-lambda", "pkg.zz::both"),
        ("known_third_party", "pkg.imports::Imports::__init__"),
        ("known_third_party", "pkg.zz::both"),
    ]
    # the bound is each literal's own, in path order: a path left out takes no row of it
    assert await read(per_literal=1) == [
        ("unnecessary-lambda", "pkg.base::Checker::visit_lambda"),
        ("known_third_party", "pkg.imports::Imports::__init__"),
    ]
    assert await read(path_prefix="pkg/z") == [
        ("unnecessary-lambda", "pkg.zz::both"),
        ("known_third_party", "pkg.zz::both"),
    ]
    assert await read(scope=build_scope(path_globs=["pkg/imports.py"])) == [
        ("known_third_party", "pkg.imports::Imports::__init__")
    ]


def _held(literal: str, path: str, scope: str, start: int, content: str = "") -> dict[str, Any]:
    return {**_fn(path, scope, start, start + 9, content), "literal": literal}


def test_a_literal_held_by_too_many_functions_is_dropped() -> None:
    def served(literals: list[str], rows: list[dict[str, Any]]) -> list[str]:
        return [row["chunk_id"] for row in literal_definitions(literals, rows)]

    three = [_held("line-too-long", f"pkg/m{i}.py", f"pkg.m{i}::check", 1) for i in range(3)]
    assert served(["line-too-long"], three[::-1]) == [row["chunk_id"] for row in three]
    four = [*three, _held("line-too-long", "pkg/m3.py", "pkg.m3::check", 1)]
    assert served(["line-too-long"], four) == []
    # the chunks of one long function are one definition, served as the first that holds it
    long = [
        _held("line-too-long", "pkg/m0.py", "pkg.m0::check", 90, f"{_CONTINUED}def check"),
        _held("line-too-long", "pkg/m0.py", "pkg.m0::check", 50, f"{_CONTINUED}def check"),
    ]
    assert served(["line-too-long"], long) == ["pkg/m0.py:pkg.m0::check:50"]
    # a read that stopped at its bound does not say how many hold the literal
    table = [_held("dry_run", "pkg/opts.py", "pkg.opts::table", n) for n in range(_LITERAL_CHUNKS)]
    assert served(["dry_run"], table) == [] and len(served(["dry_run"], table[1:])) == 1
    # an ambiguous literal takes nothing from another; the query's order of mention decides
    one = _held("dry_run", "pkg/run.py", "pkg.run::main", 7)
    assert served(["dry-run", "dry_run", "line-too-long"], [*four, one]) == [one["chunk_id"]]
    assert served(["dry_run", "line-too-long"], [*three, one])[0] == one["chunk_id"]
    # a function two literals name takes one place
    both = {**one, "literal": "dry-run"}
    assert served(["dry-run", "dry_run"], [one, both]) == [one["chunk_id"]]


class _Literal(_Defined):
    """The leg's reads over definitions and the functions that hold a literal."""

    def __init__(
        self,
        held: list[dict[str, Any]],
        *definitions: tuple[str, str],
        kinds: dict[str, str] | None = None,
    ) -> None:
        super().__init__(*definitions, kinds=kinds)
        self.held = held
        self.read: dict[str, Any] = {}

    async def literal_function_chunks(self, org, ns, model, literals, *, per_literal, **kw):
        self.read = {"literals": literals, "per_literal": per_literal}
        self.read["seconds"] = statement_timeout_var.get()
        return [row for row in self.held if row["literal"] in literals]


_READS_OPTION = _held("known_third_party", "pkg/imports.py", "pkg.imports::Imports::__init__", 447)


def test_the_function_that_reads_a_long_option_is_served_by_its_underscore_form() -> None:
    repo = _Literal([_READS_OPTION])
    report = (
        "Options are ignored\n\n```shell\ntool --enable=C0411 --known-third-party=re a.py\n```\n"
    )
    assert _framed_leg(repo, report) == (
        ["pkg.imports::Imports::__init__"],
        {"literal_definitions": 1},
    )
    assert repo.read["literals"] == ["known_third_party"]
    assert repo.read["per_literal"] == _LITERAL_CHUNKS
    # no key bounds the read, so ClickHouse stops it at the leg's own bound
    assert repo.read["seconds"] == _LITERAL_SECONDS
    # a text that marks no literal adds no read
    repo = _Literal([_READS_OPTION])
    assert _framed_leg(repo, "why is known-third-party ignored") == ([], {})
    assert repo.read == {}
    # and no more literals are read than the bound
    repo = _Literal([])
    _framed_leg(repo, " ".join(f"`rule-number-{i}`" for i in range(20)))
    assert len(repo.read["literals"]) == _MAX_LITERALS


def test_a_literal_quoted_only_inside_a_traceback_is_not_read() -> None:
    held = [_held("quota-exceeded", "pkg/quota.py", "pkg.quota::check", 3)]
    trace = (
        "Traceback (most recent call last):\n"
        '  File "/repo/pkg/api.py", line 12, in send\n'
        '    raise QuotaError("quota-exceeded")\n'
        "pkg.errors.QuotaError: 'quota-exceeded' for the tenant\n"
    )
    repo = _Literal(held)
    assert _framed_leg(repo, trace) == ([], {})
    assert repo.read == {}
    # the prose around the traceback is read
    report = f"`quota-exceeded` is raised under the limit\n\n{trace}"
    assert _framed_leg(_Literal(held), report) == (
        ["pkg.quota::check"],
        {"literal_definitions": 1},
    )


def test_a_literal_takes_a_place_the_frames_and_the_names_leave() -> None:
    emits = [
        _held("unnecessary-lambda", "pkg/base.py", "pkg.base::Checker::visit_lambda", 532),
        _held("unnecessary-lambda", "pkg/lint.py", "pkg.lint::report", 20),
    ]
    named = [("pkg/a.py", "pkg.a::Query::combine"), ("pkg/b.py", "pkg.b::Raw::combine")]
    report = "combine() raises `unnecessary-lambda` on a rebound name"
    # the two definitions of the name first, then the first function that holds the literal
    assert _framed_leg(_Literal(emits, *named), report) == (
        ["pkg.a::Query::combine", "pkg.b::Raw::combine", "pkg.base::Checker::visit_lambda"],
        {"named_definitions": 2, "literal_definitions": 1},
    )
    # a function the name already placed is not counted twice
    same = [{**emits[0], "chunk_id": "pkg/a.py:pkg.a::Query::combine"}, emits[1]]
    assert _framed_leg(_Literal(same, *named), report) == (
        ["pkg.a::Query::combine", "pkg.b::Raw::combine", "pkg.lint::report"],
        {"named_definitions": 2, "literal_definitions": 1},
    )

    class _NoNames(_Literal):
        async def symbols_named(self, org, ns, names, *, qualified, per_name):
            raise RuntimeError("read failed")

    class _NoLiterals(_Literal):
        async def literal_function_chunks(self, *a: Any, **k: Any):
            raise RuntimeError("read failed")

    # each lookup adds to the answer and neither gates the other
    assert _framed_leg(_NoNames(emits, *named), report) == (
        ["pkg.base::Checker::visit_lambda", "pkg.lint::report"],
        {"literal_definitions": 2, "definition_leg_failed": 1},
    )
    assert _framed_leg(_NoLiterals(emits, *named), report) == (
        ["pkg.a::Query::combine", "pkg.b::Raw::combine"],
        {"named_definitions": 2, "definition_leg_failed": 1},
    )


def test_a_literal_takes_the_place_a_class_leaves_in_a_long_report() -> None:
    emits = [
        _held("quota-exceeded", "pkg/api.py", "pkg.api::send", 12),
        _held("quota-exceeded", "pkg/limits.py", "pkg.limits::check", 3),
        _held("quota-exceeded", "pkg/retry.py", "pkg.retry::backoff", 40),
    ]
    repo = _Literal(
        emits, ("pkg/quota.py", "pkg.quota::Quota"), kinds={"pkg.quota::Quota": "class"}
    )
    report = "A `Quota` with no interval raises `quota-exceeded` under the limit."
    # the class takes a place, and the third function that holds the literal none
    assert _framed_leg(repo, report) == (
        ["pkg.quota::Quota", "pkg.api::send", "pkg.limits::check"],
        {"named_definitions": 1, "literal_definitions": 2},
    )
    # a long report places no class: the place it leaves goes to that function
    assert _framed_leg(repo, report, long_report=True) == (
        ["pkg.api::send", "pkg.limits::check", "pkg.retry::backoff"],
        {"literal_definitions": 3},
    )


def test_a_literal_read_slower_than_the_leg_window_leaves_the_frames_and_the_names(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.app.search import definitions
    from server.code.app.search.definitions import _definition_leg
    from server.observability import degradations

    class _Slow(_Framed):
        """A literal read that never returns, under the client's own wait."""

        seconds = 0.0
        client_timeouts = 0

        async def literal_function_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            self.seconds = statement_timeout_var.get()
            try:
                # as the client waits: entered after the leg's bound, for as long
                async with asyncio.timeout(self.seconds):
                    await asyncio.sleep(60)
            except TimeoutError:
                self.client_timeouts += 1
                raise
            return []

    class _Result:
        legs_timed_out: list[str] = []
        epistemic = ""

    async def served(repo: _Slow, leg_ms: int) -> list[str]:
        leg = _definition_leg(
            repo,  # type: ignore[arg-type]
            "o",
            "n",
            "m",
            query=f"`quota-exceeded` is raised under the limit\n\n{_REPORT}",
            long_report=False,
            run=True,
            work=work,
            path_prefix="",
            scope=None,
            leg_ms=leg_ms,
        )
        legs = {"definition": (leg, [])}
        (rows,) = await search_legs.run_legs(legs, result=result, work=work, deadline_ms=leg_ms)
        return [row["scope"] for row in rows]

    # a window shorter than the read's own bound: the read gets its share of it
    repo, result, work = _Slow(), _Result(), {}
    with caplog.at_level(logging.INFO, logger="server.code.app.search.definitions"):
        assert asyncio.run(served(repo, 400)) == [
            "pkg.query::Query::_merge",
            "pkg.query::Query::combine",
            "pkg.query::RawQuery::combine",
        ]
    assert result.legs_timed_out == [] and "legs_timed_out" not in work
    assert (work["frame_definitions"], work["named_definitions"]) == (2, 1)
    assert work["literal_read_cut"] == 1  # so the run is not memoised
    assert repo.seconds == 0.2 and work["leg_phase_ms"] < 400
    # the read reaching its bound is an answer: the client's wait did not end, and
    # nothing is logged as a fault
    assert repo.client_timeouts == 0
    assert [(r.levelno, r.getMessage()) for r in caplog.records] == [
        (logging.INFO, "code.search literal lookup stopped at its bound of 0.2 s")
    ]
    # without a window, and under a long one, the bound is the read's own
    assert _literal_seconds(None) == _literal_seconds(5000) == _LITERAL_SECONDS
    assert _literal_seconds(1) == 0.0005

    # cut by that fixed bound, the read is still an answer: nothing in `degraded`; the
    # run counts the cut, since a slow store can cut a rare literal's read too
    async def noted() -> list[str]:
        degradations.begin()
        await served(_Slow(), 5000)
        return degradations.current()

    monkeypatch.setattr(definitions, "_LITERAL_SECONDS", 0.05)
    repo, result, work = _Slow(), _Result(), {}
    assert asyncio.run(noted()) == []
    assert work["literal_read_cut"] == 1


# ---- the leg inside search() --------------------------------------------------------

_UNIT = dict(
    kind="function",
    start_line=1,
    end_line=5,
    content="x",
    symbol_ids=[],
    context_description="",
)


class _Repo:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.kw: dict[str, Any] = {}

    async def code_corpus_stats(self, org: str, ns: str, tokens: list[str]) -> Any:
        return {t: 3 for t in tokens}, 100, 56.0

    async def lexical_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return [
            {"chunk_id": "a", "lex_score": 4.0, "path": "src/a.cpp", "scope": "f", **_UNIT},
            {"chunk_id": "b", "lex_score": 1.0, "path": "src/b.cpp", "scope": "g", **_UNIT},
        ]

    async def vector_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return [
            {"chunk_id": "c", "distance": 0.1, "path": "src/c.cpp", "scope": "h", **_UNIT},
            {"chunk_id": "a", "distance": 0.2, "path": "src/a.cpp", "scope": "f", **_UNIT},
        ]

    async def symbols_named(
        self, org: str, ns: str, names: list[str], *, qualified: list[str], per_name: int
    ) -> list[dict[str, Any]]:
        self.calls.append("symbols_named")
        self.kw["names"], self.kw["qualified"] = names, qualified
        return [
            _sym("parse_quota", "DB::parse_quota", "src/d.cpp"),
            _sym("parse_quota", "DB::Other::parse_quota", "src/other.cpp"),
            _sym("load_quota", "DB::load_quota", "src/b.cpp"),
        ]

    async def definition_chunks(
        self, org: str, ns: str, model: str, definitions: list[tuple[str, str]], **k: Any
    ) -> list[dict[str, Any]]:
        self.calls.append("definition_chunks")
        self.kw["definitions"], self.kw["scope"] = definitions, k["scope"]
        return [
            # the two IN lists also admit a name defined in another listed file
            {"chunk_id": "x", "path": "src/b.cpp", "scope": "DB::parse_quota", **_UNIT},
            {"chunk_id": "b", "path": "src/b.cpp", "scope": "DB::load_quota", **_UNIT},
            {"chunk_id": "d", "path": "src/d.cpp", "scope": "DB::parse_quota", **_UNIT},
        ]

    async def symbols_fuzzy(self, *a: Any, **k: Any) -> list[Any]:
        return []

    async def unit_signals(self, *a: Any, **k: Any) -> dict[str, Any]:
        return {}

    async def scope_file_count(self, *a: Any, **k: Any) -> int:
        return 3


class _Embedder:
    model_name = "fake-embed"

    async def embed(self, text: str) -> list[float]:
        return [0.1, 0.2, 0.3]


def _search(repo: _Repo, query: str, *, top_k: int = 5, **kw: Any) -> Any:
    with (
        patch.object(settings, "code_fusion_signals", False),
        patch.object(settings, "code_search_pr_leg", "off"),
    ):
        return asyncio.run(
            cs.search(repo, "o", "ns", query=query, top_k=top_k, embedder=_Embedder(), **kw)
        )


def test_a_query_of_plain_words_adds_no_reads() -> None:
    repo = _Repo()
    res = _search(repo, "how does quota enforcement work")
    assert repo.calls == [] and "named_definitions" not in res.score_explanation
    assert [u.unit_id for u in res.units] == ["a", "c", "b"]


def test_the_leg_reads_the_report_a_caller_sends_with_its_query() -> None:
    query = "how does quota enforcement work"
    plain = _search(_Repo(), query)
    repo = _Repo()
    res = _search(repo, query, report=f"{query}\n\nparse_quota() returns nothing")
    # the name is read from the report; every other leg reads the query
    assert repo.kw["names"] == ["parse_quota"]
    assert [u.unit_id for u in res.units] == ["a", "d", "c", "b"]
    scores = {u.unit_id: u.score for u in res.units}
    assert {u.unit_id: u.score for u in plain.units} == {k: scores[k] for k in "acb"}
    assert res.retrieval_confidence == plain.retrieval_confidence
    # no report: the query is the text the leg reads
    assert [u.unit_id for u in _search(_Repo(), query, report="").units] == ["a", "c", "b"]


class _QuotaClass(_Repo):
    """A namespace where `Quota` is a class, its skeleton the chunk `d`."""

    async def symbols_named(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        return [_sym("Quota", "DB::Quota", "src/d.cpp", "class")]

    async def definition_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
        unit = {**_UNIT, "kind": "class_skeleton"}
        return [{"chunk_id": "d", "path": "src/d.cpp", "scope": "DB::Quota", **unit}]


def test_a_class_is_served_for_a_question_that_names_it_and_not_for_a_long_report(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 48)

    def served(query: str, report: str = "") -> tuple[list[str], int]:
        res = _search(_QuotaClass(), query, report=report)
        return [u.unit_id for u in res.units], res.retrieval_work.get("named_definitions", 0)

    mention = "A `Quota` with no interval is never enforced."
    body = " ".join(f"word{i}" for i in range(50))  # as long as an issue body
    pasted = "```python\nquota = load()\n```"

    def sent(text: str) -> tuple[list[str], int]:
        # as a plugin sends a text of several lines
        return served(" ".join(text.split()), text)

    # a bug report, long and with a pasted block: the class it names takes no place
    assert sent(f"{body}\n\n{mention}\n\n{pasted}") == (["a", "c", "b"], 0)
    # a task of that length written in prose names the class it changes, and gets it
    assert sent(f"Add a timeout to `Quota`.\n\n{body}") == (["a", "d", "c", "b"], 1)
    # as does a short question, with a pasted block or without
    assert sent(f"What does `Quota` hold?\n\n{pasted}") == (["a", "d", "c", "b"], 1)
    assert sent("What does `Quota` hold?\nI need to extend it.") == (["a", "d", "c", "b"], 1)
    # as does a text that is the whole query, at either length
    assert served(mention) == (["a", "d", "c", "b"], 1)
    assert served(f"{body} {mention}") == (["a", "d", "c", "b"], 1)


def test_a_long_text_with_a_pasted_block_sent_as_the_query_alone_keeps_its_class(
    monkeypatch,
) -> None:
    monkeypatch.setattr(settings, "code_search_query_max_tokens", 48)
    body = " ".join(f"word{i}" for i in range(50))  # as long as an issue body
    text = f"{body}\n\nA `Quota` with no interval is never enforced.\n\n```python\nq = load()\n```"
    # the block is read from `report`: a caller that sends the query alone, as the SDKs
    # do, sent no report, whatever the query holds
    res = _search(_QuotaClass(), text)
    assert [u.unit_id for u in res.units] == ["a", "d", "c", "b"]
    assert res.retrieval_work["named_definitions"] == 1
    # the same text sent as `report` beside its one-line query is the long report
    res = _search(_QuotaClass(), " ".join(text.split()), report=text)
    assert [u.unit_id for u in res.units] == ["a", "c", "b"]


def test_the_first_named_definition_is_served_after_the_first_unit() -> None:
    plain = _search(_Repo(), "how does quota enforcement work")
    repo = _Repo()
    res = _search(repo, "why does parse_quota() ignore what Quota.load_quota returns")
    assert repo.calls == ["symbols_named", "definition_chunks"]
    assert (repo.kw["names"], repo.kw["qualified"]) == (
        ["load_quota", "parse_quota"],
        ["Quota.load_quota"],
    )
    assert repo.kw["definitions"] == [
        ("src/d.cpp", "DB::parse_quota"),
        ("src/other.cpp", "DB::Other::parse_quota"),
    ]
    assert repo.kw["scope"] is None
    # d, which only the definition leg found, is served after a at a's score, and the
    # other units keep the scores they have without the leg
    assert [u.unit_id for u in plain.units] == ["a", "c", "b"]
    assert [u.unit_id for u in res.units] == ["a", "d", "c", "b"]
    scores = {u.unit_id: u.score for u in res.units}
    assert scores["d"] == scores["a"]
    assert {u.unit_id: u.score for u in plain.units} == {k: scores[k] for k in "acb"}
    assert {u.unit_id: u.via for u in res.units}["d"] == "definition"
    assert "named_definitions=1" in res.score_explanation
    assert res.retrieval_work["named_definitions"] == 1
    # confidence and abstention are read off the other legs
    assert res.retrieval_confidence == plain.retrieval_confidence
    assert (res.abstain, res.retrieval_risk) == (plain.abstain, plain.retrieval_risk)
    assert res.top_similarity == plain.top_similarity
    # a definition a content leg found rises to the same place: b, lexical #2, passes
    # vector-only c; the name mentioned second is not read
    res = _search(_Repo(), "why does load_quota() ignore what parse_quota returns")
    assert [(u.unit_id, u.via) for u in res.units] == [
        ("a", "both"),
        ("b", "lexical"),
        ("c", "vector"),
    ]


def test_one_leg_finding_the_definition_does_not_put_it_first() -> None:
    class _Deep(_Repo):
        async def lexical_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            rows = [
                {"chunk_id": f"l{i}", "lex_score": 1.0, "path": f"src/l{i}.cpp", "scope": "f"}
                for i in range(1, 61)
            ]
            rows[49] = {"chunk_id": "d", "lex_score": 1.0, "path": "src/d.cpp", "scope": "g"}
            return [{**row, **_UNIT} for row in rows]

    # the lexical leg runs alone and has the definition at rank 50: it is served
    # second, level with that leg's first hit
    res = _search(_Deep(), "why does parse_quota() fail", legs="lexical")
    assert [(u.unit_id, u.lexical_rank) for u in res.units[:3]] == [("l1", 1), ("d", 50), ("l2", 2)]
    assert res.units[1].score == res.units[0].score
    # the same when a vector leg was asked for and returned nothing
    with patch.object(_Deep, "vector_search_chunks", return_value=[]):
        res = _search(_Deep(), "why does parse_quota() fail")
    assert [u.unit_id for u in res.units[:3]] == ["l1", "d", "l2"]


def test_a_definition_agents_use_is_still_served_second() -> None:
    class _Used(_Repo):
        async def unit_signals(self, *a: Any, **k: Any) -> dict[str, Any]:
            return {cid: (9.0, 0.0, naive_utc_now()) for cid in "bd"}

    # d, which no content leg found, is not read by the outcome boost: it would pass a
    # at a's own score
    res = _search(_Used(), "why does parse_quota() fail")
    assert [u.unit_id for u in res.units] == ["a", "d", "b", "c"]
    assert res.units[1].score == res.units[0].score
    # b, lexical #2, is boosted past c as without the leg, then served level with a
    plain = _search(_Used(), "how does quota enforcement work")
    assert [u.unit_id for u in plain.units] == ["a", "b", "c"]
    res = _search(_Used(), "why does load_quota() fail")
    assert [(u.unit_id, u.score) for u in res.units] == [
        ("a", plain.units[0].score),
        ("b", plain.units[0].score),
        ("c", plain.units[2].score),
    ]


def test_a_definition_near_the_askers_work_is_still_served_second() -> None:
    class _Near(_Repo):
        async def symbols_named(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            return [_sym("parse_quota", "DB::parse_quota", "lib/d.cpp")]

        async def definition_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            return [{"chunk_id": "d", "path": "lib/d.cpp", "scope": "DB::parse_quota", **_UNIT}]

    # the tie-break swaps a near-tie toward the asker's directories, and a definition
    # level with the first unit is an exact one
    res = _search(_Near(), "why does parse_quota() fail", user_recent_dirs=["lib"])
    assert [u.unit_id for u in res.units] == ["a", "d", "c", "b"]


def test_a_reranker_orders_the_other_units_and_the_definition_follows_its_first() -> None:
    async def reversed_head(endpoint: str, query: str, units: list[CodeUnit], **k: Any) -> Any:
        return list(reversed(units)), True

    with patch("server.code.app.search.rerank._rerank_units", reversed_head):
        plain = _search(_Repo(), "how does quota enforcement work", rerank_endpoint="builtin:x")
        res = _search(_Repo(), "why does parse_quota() fail", rerank_endpoint="builtin:x")
    # the reranker leaves the scores as they were, and its order is the one served
    assert [u.unit_id for u in plain.units] == ["b", "c", "a"]
    assert plain.units[0].score < plain.units[2].score
    assert [u.unit_id for u in res.units] == ["b", "d", "c", "a"]
    assert res.units[1].score == res.units[0].score


def test_a_definition_the_reranker_read_is_still_served_after_its_first_unit() -> None:
    async def model_order(endpoint: str, query: str, units: list[CodeUnit], **k: Any) -> Any:
        by_id = {u.unit_id: u for u in units}
        return [by_id[cid] for cid in "cab"], True

    # b defines load_quota and a content leg found it: the reranker read it and put it
    # last, and it is served after the reranker's first unit, level with it
    with patch("server.code.app.search.rerank._rerank_units", model_order):
        res = _search(_Repo(), "why does load_quota() fail", rerank_endpoint="builtin:x")
    assert [u.unit_id for u in res.units] == ["c", "b", "a"]
    assert res.units[1].score == res.units[0].score < res.units[2].score


def test_the_listwise_pick_reads_the_definitions_and_its_picks_go_ahead_of_them() -> None:
    class _Picks:
        provider, model = "stub", "pick-model"

        async def complete(self, system: str, user: str, **kw: Any) -> Any:
            # the call after the pick's, for the cause sentence, is answered NONE
            pick = system == _PICK_SYSTEM
            if pick:
                self.user = user
            return LLMResult(
                text='{"picks": [3, 1], "confidence": "high"}' if pick else "NONE",
                tokens_in=1,
                tokens_out=1,
                provider="stub",
                model="pick-model",
            )

    model = _Picks()
    with (
        patch.object(settings, "code_search_pick_model", "pick-model"),
        patch("server.llm.client.get_llm_client_without_fallback", lambda name, **k: model),
    ):
        res = _search(_Repo(), "why does parse_quota() fail", rerank_endpoint="builtin:pick")
    # d, which only the definition leg found, is a candidate where it is served without
    # the pick, second; the model's two picks are served first and nothing is placed
    # after them a second time
    candidates = model.user.split("Candidates:\n")[1].split("\n\n")[0].split("\n")
    assert [line.split()[1] for line in candidates] == [
        "src/a.cpp:1-5",
        "src/d.cpp:1-5",
        "src/c.cpp:1-5",
        "src/b.cpp:1-5",
    ]
    assert [u.unit_id for u in res.units] == ["b", "d", "a", "c"]
    assert (res.pick_confidence, res.pick_cause) == ("high", "")


def test_the_askers_directories_do_not_reorder_what_a_reranker_ordered() -> None:
    class _Lib(_Repo):
        async def vector_search_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            return [
                {"chunk_id": "c", "distance": 0.1, "path": "lib/c.cpp", "scope": "h", **_UNIT},
                {"chunk_id": "a", "distance": 0.2, "path": "src/a.cpp", "scope": "f", **_UNIT},
            ]

    async def reversed_head(endpoint: str, query: str, units: list[CodeUnit], **k: Any) -> Any:
        return list(reversed(units)), True

    # c is in the asker's directory and within a near-tie of b: the tie-break runs on
    # the fused order, where c is already ahead of b, and not on the reranker's
    with patch("server.code.app.search.rerank._rerank_units", reversed_head):
        res = _search(
            _Lib(),
            "how does quota enforcement work",
            rerank_endpoint="builtin:x",
            user_recent_dirs=["lib"],
        )
    assert [u.unit_id for u in res.units] == ["b", "c", "a"]
    assert abs(res.units[0].score - res.units[1].score) < 0.05 * res.units[0].score
    assert "user_tiebreak" not in res.score_explanation
    # the asker works in src: the tie-break lifts b over c on the fused order, the
    # reranker reverses that, and the explanation says the swap was before it
    # (saturation off for the page without a reranker: it sorts that page by score)
    with patch.object(settings, "code_search_file_saturation", 0.0):
        plain = _search(_Lib(), "how does quota enforcement work", user_recent_dirs=["src"])
    assert [u.unit_id for u in plain.units] == ["a", "b", "c"]
    assert "user_tiebreak=applied" in plain.score_explanation
    with patch("server.code.app.search.rerank._rerank_units", reversed_head):
        res = _search(
            _Lib(),
            "how does quota enforcement work",
            rerank_endpoint="builtin:x",
            user_recent_dirs=["src"],
        )
    assert [u.unit_id for u in res.units] == ["c", "b", "a"]
    assert "user_tiebreak=before_rerank" in res.score_explanation


def test_the_priors_score_the_other_units_as_they_do_without_the_leg() -> None:
    class _Unserved(_Repo):
        async def definition_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            return []

    def run(repo: _Repo) -> Any:
        with patch.object(settings, "code_search_pr_leg", "off"):
            return asyncio.run(
                cs.search(
                    repo, "o", "ns", query="why does parse_quota() fail", embedder=_Embedder()
                )
            )

    without, served = run(_Unserved()), run(_Repo())
    assert [u.unit_id for u in served.units] == ["a", "d", "c", "b"]
    assert [(u.unit_id, u.score) for u in served.units if u.unit_id != "d"] == [
        (u.unit_id, u.score) for u in without.units
    ]


def test_a_name_behind_an_unrecorded_owner_adds_no_definition() -> None:
    plain = _search(_Repo(), "how does quota enforcement work")
    repo = _Repo()
    res = _search(repo, "why does json.parse_quota(payload) fail")
    assert repo.kw["definitions"] == []
    assert [(u.unit_id, u.via) for u in res.units] == [(u.unit_id, u.via) for u in plain.units]
    assert "named_definitions" not in res.retrieval_work


def test_the_leg_serves_the_definitions_of_the_first_name_that_has_a_chunk() -> None:
    class _Many(_Repo):
        async def symbols_named(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            return [
                *[_sym(f"fn_{i}", f"DB::fn_{i}", "src/m.cpp") for i in range(6)],
                _sym("fn_1", "DB::Other::fn_1", "src/n.cpp"),
            ]

        async def definition_chunks(
            self, org: str, ns: str, model: str, definitions: list[tuple[str, str]], **k: Any
        ) -> list[dict[str, Any]]:
            self.kw["definitions"] = definitions
            return [
                {"chunk_id": "n1", "path": "src/n.cpp", "scope": "DB::Other::fn_1", **_UNIT},
                *[  # fn_0 has no chunk of its own
                    {"chunk_id": f"m{i}", "path": "src/m.cpp", "scope": f"DB::fn_{i}", **_UNIT}
                    for i in reversed(range(1, 6))
                ],
            ]

    repo = _Many()
    res = _search(repo, "fn_0 fn_1 fn_2 fn_3 fn_4 fn_5 all fail", top_k=10)
    assert len(repo.kw["definitions"]) == 7  # six names, one of them defined twice
    assert [u.unit_id for u in res.units if u.via == "definition"] == ["m1", "n1"]


def test_a_name_defined_only_in_tests_is_served_when_the_query_asks_for_tests() -> None:
    class _TestOnly(_Repo):
        async def symbols_named(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            return [_sym("parse_quota", "tests.q::parse_quota", "tests/d.cpp")]

        async def definition_chunks(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            self.kw["definitions"] = a[3]
            return [
                {"chunk_id": "d", "path": "tests/d.cpp", "scope": "tests.q::parse_quota", **_UNIT}
            ]

    repo = _TestOnly()
    res = _search(repo, "why does parse_quota() fail")
    assert repo.kw["definitions"] == [] and "named_definitions" not in res.retrieval_work
    assert [u.unit_id for u in res.units] == ["a", "c", "b"]
    res = _search(_TestOnly(), "which test covers parse_quota()")
    assert [u.unit_id for u in res.units] == ["a", "d", "c", "b"]


def test_a_vector_only_run_skips_the_leg_and_a_constraint_reaches_its_chunk_read() -> None:
    repo = _Repo()
    _search(repo, "why does parse_quota() fail", legs="vector")
    assert repo.calls == []
    repo = _Repo()
    scope = build_scope(path_globs=["src/**"])
    _search(repo, "why does parse_quota() fail", scope=scope)
    assert repo.kw["scope"] is scope


def test_a_failed_read_degrades_to_the_other_legs() -> None:
    class _Broken(_Repo):
        async def symbols_named(self, *a: Any, **k: Any) -> list[dict[str, Any]]:
            raise RuntimeError("table code_symbol_names does not exist")

    res = _search(_Broken(), "why does parse_quota() fail")
    assert [u.unit_id for u in res.units] == ["a", "c", "b"]
    assert "named_definitions" not in res.retrieval_work


def test_a_function_that_holds_a_marked_literal_is_served_after_the_first_unit() -> None:
    class _Emits(_Repo):
        async def literal_function_chunks(
            self, org: str, ns: str, model: str, literals: list[str], **k: Any
        ) -> list[dict[str, Any]]:
            self.calls.append("literal_function_chunks")
            self.kw["literals"], self.kw["scope"] = literals, k["scope"]
            emits = {"path": "src/e.cpp", "scope": "DB::emit", "literal": literals[0], **_UNIT}
            return [{"chunk_id": "e", **emits}]

    plain = _search(_Repo(), "how does quota enforcement work")
    repo = _Emits()
    res = _search(repo, "why is `quota-exceeded` raised under the limit")
    assert repo.calls == ["literal_function_chunks"] and repo.kw["literals"] == ["quota-exceeded"]
    assert [(u.unit_id, u.via) for u in res.units] == [
        ("a", "both"),
        ("e", "definition"),
        ("c", "vector"),
        ("b", "lexical"),
    ]
    scores = {u.unit_id: u.score for u in res.units}
    assert scores["e"] == scores["a"]
    assert {u.unit_id: u.score for u in plain.units} == {k: scores[k] for k in "acb"}
    assert res.retrieval_work["literal_definitions"] == 1
    assert "literal_definitions=1" in res.score_explanation
    # a vector-only run skips the read, and a constraint reaches it
    repo = _Emits()
    _search(repo, "why is `quota-exceeded` raised under the limit", legs="vector")
    assert repo.calls == []
    scope = build_scope(path_globs=["src/**"])
    _search(repo, "why is `quota-exceeded` raised under the limit", scope=scope)
    assert repo.kw["scope"] is scope
