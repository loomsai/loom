"""Every integration test that needs a Postgres runs in the `integration-postgres` job.

The ClickHouse-only integration parts and the Lite run have no Postgres, so a test that
needs one skips there and runs only where that job names it. The census reads the job's
pytest commands from ci.yml and the integration modules with ast:

- A Postgres skip is a skip taken when the run is not of the Postgres authority (a
  skipif, an `if` before pytest.skip, or `pg.enabled() or pytest.skip(...)`), or when
  LOOM_PG_DSN or LOOM_ROUTER_PG_DSN is missing from the environment.
- A Postgres source is a top-level function that holds a Postgres skip, calls a source,
  or is a fixture taking a Postgres fixture; imports and `name = alias.attr` carry it
  from module to module.
- A file that imports _pg_database, binds a source, skips at module level (`pytestmark`
  or a module-level skip), has a helper that is a source, or has a test that holds a DSN
  skip or uses a source is named whole. Elsewhere a test holding a Postgres skip, its
  own or a mark bound to a name at module level, is named whole or by node id.
"""

from __future__ import annotations

import ast
import functools
import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
JOB = "integration-postgres"
DSN_NAMES = {"LOOM_PG_DSN", "LOOM_ROUTER_PG_DSN"}
PACKAGE = "tests.integration"

_NAMED = re.compile(r"(tests/integration/[\w/]*test_\w+\.py)(?:::(\w+))?")


@dataclass
class Census:
    whole: set[str] = field(default_factory=set)
    cases: set[str] = field(default_factory=set)


def _job(root: Path) -> dict:
    workflow = yaml.safe_load((root / ".github/workflows/ci.yml").read_text())
    return workflow["jobs"][JOB]


def named_in_job(root: Path) -> tuple[set[str], set[str]]:
    """The files the job's steps name whole, and the `path::name` node ids they name."""
    lines = (line for step in _job(root)["steps"] for line in step.get("run", "").splitlines())
    # Bash ignores a word starting with `#` and the rest of its line. A folded `>-` step
    # reaches here as one line, so a comment in it hides every path after it.
    text = "\n".join(re.sub(r"(^|\s)#.*", "", line) for line in lines)
    files, node_ids = set(), set()
    for path, name in _NAMED.findall(text):
        if name:
            node_ids.add(f"{path}::{name}")
        else:
            files.add(path)
    return files, node_ids


def _is_skip(node: ast.AST) -> bool:
    """pytest.skip(...)"""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "skip"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pytest"
    )


def _is_skipif(node: ast.AST) -> bool:
    """pytest.mark.skipif(...), however the mark is reached."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "skipif"
    )


def _calls_skip(nodes: list[ast.stmt]) -> bool:
    return any(_is_skip(n) for stmt in nodes for n in ast.walk(stmt))


def _is_dsn_read(node: ast.AST) -> bool:
    """os.environ.get('X'), os.environ['X'], os.getenv('X') or 'X' in os.environ."""

    def environ(value: ast.AST) -> bool:
        return isinstance(value, ast.Attribute | ast.Name) and (
            getattr(value, "attr", None) or getattr(value, "id", "")
        ).endswith("environ")

    def dsn(value: ast.AST) -> bool:
        return isinstance(value, ast.Constant) and value.value in DSN_NAMES

    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.args:
        if node.func.attr == "get" and environ(node.func.value):
            return dsn(node.args[0])
        if node.func.attr == "getenv":
            return dsn(node.args[0])
    if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
        return environ(node.value) and dsn(node.slice)
    if isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], ast.In):
        return dsn(node.left) and environ(node.comparators[0])
    return False


def _missing_dsn(test: ast.AST) -> bool:
    """A condition that holds when a DSN is not in the environment."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _is_dsn_read(test.operand)
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and isinstance(test.ops[0], ast.NotIn):
        return _is_dsn_read(ast.Compare(test.left, [ast.In()], test.comparators))
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        return any(_missing_dsn(value) for value in test.values)
    return False


def _is_pg_enabled(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "enabled"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "pg"
    )


def _postgres_compare(node: ast.AST, op: type[ast.cmpop]) -> bool:
    """`X <op> 'postgres'` where X names the storage authority."""
    if not (isinstance(node, ast.Compare) and len(node.ops) == 1 and isinstance(node.ops[0], op)):
        return False
    sides = [node.left, node.comparators[0]]
    postgres = [s for s in sides if isinstance(s, ast.Constant) and s.value == "postgres"]
    other = [s for s in sides if s not in postgres]
    if len(postgres) != 1 or len(other) != 1:
        return False
    source = ast.unparse(other[0])
    return "storage_authority" in source or "LOOM_STORAGE_AUTHORITY" in source


def _not_postgres(test: ast.AST) -> bool:
    """A condition that holds when the run is not of the Postgres authority."""
    if _postgres_compare(test, ast.NotEq):
        return True
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        return _is_pg_enabled(test.operand) or _postgres_compare(test.operand, ast.Eq)
    if isinstance(test, ast.BoolOp) and isinstance(test.op, ast.Or):
        return any(_not_postgres(value) for value in test.values)
    return False


def _skips(nodes: list[ast.AST]) -> tuple[bool, bool]:
    """Whether these nodes hold an authority skip, and whether they hold a DSN skip."""
    authority = dsn = False
    for node in (n for root in nodes for n in ast.walk(root)):
        if _is_skipif(node):
            condition = node.args[0] if node.args else None
            for keyword in node.keywords:
                if keyword.arg == "condition":
                    condition = keyword.value
            authority |= condition is not None and _not_postgres(condition)
            dsn |= condition is not None and _missing_dsn(condition)
        elif isinstance(node, ast.If):
            if _calls_skip(node.body):
                authority |= _not_postgres(node.test)
                dsn |= _missing_dsn(node.test)
            if _calls_skip(node.orelse):
                authority |= _is_pg_enabled(node.test) or _postgres_compare(node.test, ast.Eq)
                dsn |= _is_dsn_read(node.test)
        elif isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            for i, value in enumerate(node.values[:-1]):
                if any(_is_skip(later) for later in node.values[i + 1 :]):
                    authority |= _is_pg_enabled(value)
                    dsn |= _is_dsn_read(value)
    return authority, dsn


def _is_fixture(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    for decorator in function.decorator_list:
        target = decorator.func if isinstance(decorator, ast.Call) else decorator
        name = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
        if name == "fixture":
            return True
    return False


@dataclass
class _Function:
    """What the census needs of one top-level function, read once."""

    authority: bool
    dsn: bool
    calls: set[str]
    # (alias, attr) for a call `alias.attr(...)`
    attribute_calls: set[tuple[str, str]]
    # the parameters of a fixture or a test: the fixtures it takes
    fixtures: set[str]

    @classmethod
    def read(
        cls, node: ast.FunctionDef | ast.AsyncFunctionDef, marks: dict[str, ast.AST]
    ) -> _Function:
        # A decorator naming a module-level mark, `@PG_ONLY` or `marks=PG_ONLY` in a
        # parametrized row, skips as the mark does.
        named = [
            marks[n.id]
            for d in node.decorator_list
            for n in ast.walk(d)
            if isinstance(n, ast.Name) and n.id in marks
        ]
        authority, dsn = _skips([node, *named])
        calls, attribute_calls = set(), set()
        for call in ast.walk(node):
            if not isinstance(call, ast.Call):
                continue
            if isinstance(call.func, ast.Name):
                calls.add(call.func.id)
            elif isinstance(call.func, ast.Attribute) and isinstance(call.func.value, ast.Name):
                attribute_calls.add((call.func.value.id, call.func.attr))
        fixtures = set()
        if _is_fixture(node) or node.name.startswith("test_"):
            arguments = node.args
            fixtures = {
                a.arg for a in [*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs]
            }
        return cls(authority, dsn, calls, attribute_calls, fixtures)


@dataclass
class _Module:
    path: str
    functions: dict[str, _Function] = field(default_factory=dict)
    # local name -> (module, name) for `from tests.integration.<m> import name`
    imported: dict[str, tuple[str, str]] = field(default_factory=dict)
    # alias -> module for `from tests.integration import <m> as alias`
    aliases: dict[str, str] = field(default_factory=dict)
    # local name -> (module, name) for a top-level `name = alias.attr`
    rebound: dict[str, tuple[str, str]] = field(default_factory=dict)
    imports_pg_database: bool = False
    skips_at_top_level: bool = False
    sources: set[str] = field(default_factory=set)


def _load(path: Path, root: Path) -> tuple[str, _Module]:
    relative = path.relative_to(root)
    tree = ast.parse(path.read_text(), filename=str(path))
    module = _Module(path=relative.as_posix())
    top_level = [
        s
        for s in tree.body
        if not isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
    ]
    # `name = pytest.mark.skipif(...)`: a mark the tests that wear it apply one by one.
    marks = {
        s.targets[0].id: s.value
        for s in top_level
        if isinstance(s, ast.Assign)
        and len(s.targets) == 1
        and isinstance(s.targets[0], ast.Name)
        and s.targets[0].id != "pytestmark"
    }
    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef):
            module.functions[stmt.name] = _Function.read(stmt, marks)
    # The file skips whole through `pytestmark` or a skip taken at import.
    file_skips: list[ast.AST] = []
    for stmt in top_level:
        if isinstance(stmt, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == "pytestmark" for t in stmt.targets
        ):
            file_skips.append(stmt)
            file_skips += [
                marks[n.id]
                for n in ast.walk(stmt.value)
                if isinstance(n, ast.Name) and n.id in marks
            ]
        elif isinstance(stmt, ast.If) or _calls_skip([stmt]):
            file_skips.append(stmt)
    module.skips_at_top_level = any(_skips(file_skips))
    # Imports inside a function count as the module's: a fixture may import its helper.
    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.ImportFrom) and stmt.module:
            for alias in stmt.names:
                local = alias.asname or alias.name
                if stmt.module == PACKAGE:
                    module.aliases[local] = f"{PACKAGE}.{alias.name}"
                    module.imports_pg_database |= alias.name == "_pg_database"
                elif stmt.module.startswith(f"{PACKAGE}."):
                    module.imported[local] = (stmt.module, alias.name)
                    module.imports_pg_database |= stmt.module == f"{PACKAGE}._pg_database"
        elif isinstance(stmt, ast.Import):
            for alias in stmt.names:
                if alias.asname and alias.name.startswith(f"{PACKAGE}."):
                    module.aliases[alias.asname] = alias.name
                    module.imports_pg_database |= alias.name == f"{PACKAGE}._pg_database"
    for stmt in top_level:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
            and isinstance(stmt.value, ast.Attribute)
            and isinstance(stmt.value.value, ast.Name)
            and stmt.value.value.id in module.aliases
        ):
            target = module.aliases[stmt.value.value.id]
            module.rebound[stmt.targets[0].id] = (target, stmt.value.attr)
    return ".".join(relative.with_suffix("").parts), module


class _Sources:
    """Every Postgres source of every integration module, found to a fixed point."""

    def __init__(self, modules: dict[str, _Module]):
        self.modules = modules
        # A conftest fixture reaches every test without an import.
        self.conftest = modules.get(f"{PACKAGE}.conftest")
        changed = True
        while changed:
            changed = False
            for module in modules.values():
                for name, function in module.functions.items():
                    if name not in module.sources and (
                        function.authority or function.dsn or self.uses_source(module, function)
                    ):
                        module.sources.add(name)
                        changed = True

    def _bound(self, origin: tuple[str, str]) -> bool:
        module = self.modules.get(origin[0])
        return module is not None and self.in_scope(module, origin[1])

    def in_scope(self, module: _Module, name: str) -> bool:
        if name in module.sources:
            return True
        origin = module.imported.get(name) or module.rebound.get(name)
        return origin is not None and self._bound(origin)

    def binds_source(self, module: _Module) -> bool:
        return any(self._bound(o) for o in [*module.imported.values(), *module.rebound.values()])

    def uses_source(self, module: _Module, function: _Function) -> bool:
        return (
            any(self.in_scope(module, name) for name in function.calls | function.fixtures)
            or any(
                alias in module.aliases and self._bound((module.aliases[alias], attr))
                for alias, attr in function.attribute_calls
            )
            or bool(self.conftest and function.fixtures & self.conftest.sources)
        )


@functools.cache
def census(root: Path) -> Census:
    """The files that must run whole in the job, and the cases that must be named."""
    integration = root / "tests" / "integration"
    modules = dict(_load(path, root) for path in sorted(integration.rglob("*.py")))
    sources = _Sources(modules)
    result = Census()
    for module in modules.values():
        if not Path(module.path).name.startswith("test_"):
            continue
        tests = {n: f for n, f in module.functions.items() if n.startswith("test_")}
        whole = (
            module.imports_pg_database
            or sources.binds_source(module)
            or module.skips_at_top_level
            or any(name not in tests for name in module.sources)
            or any(f.dsn or sources.uses_source(module, f) for f in tests.values())
        )
        if whole:
            result.whole.add(module.path)
            continue
        for name, function in tests.items():
            if function.authority:
                result.cases.add(f"{module.path}::{name}")
    return result


def missing_files(root: Path) -> list[str]:
    files, _ = named_in_job(root)
    return sorted(census(root).whole - files)


def missing_cases(root: Path) -> list[str]:
    files, node_ids = named_in_job(root)
    return sorted(
        case
        for case in census(root).cases
        if case not in node_ids and case.split("::")[0] not in files
    )


def test_every_postgres_only_integration_file_runs_whole_in_the_postgres_job():
    missing = missing_files(ROOT)
    assert not missing, (
        f"these files need a Postgres; name them whole in a pytest step of the {JOB} "
        f"job (.github/workflows/ci.yml): {missing}"
    )


def test_every_postgres_authority_case_is_named():
    missing = missing_cases(ROOT)
    assert not missing, (
        f"these cases run only under the Postgres authority; name them in a pytest step "
        f"of the {JOB} job (.github/workflows/ci.yml): {missing}"
    )


def test_a_named_node_id_exists_in_its_file():
    _, node_ids = named_in_job(ROOT)
    for node_id in sorted(node_ids):
        path, name = node_id.split("::")
        tree = ast.parse((ROOT / path).read_text())
        functions = {
            s.name for s in tree.body if isinstance(s, ast.FunctionDef | ast.AsyncFunctionDef)
        }
        assert name in functions, f"{node_id} names no top-level function of {path}"


def test_the_job_declares_the_postgres_authority_and_both_dsns():
    env = _job(ROOT)["env"]
    assert env.get("LOOM_STORAGE_AUTHORITY") == "postgres"
    assert env.get("LOOM_PG_DSN")
    assert env.get("LOOM_ROUTER_PG_DSN")


_HELPERS = {
    "_pg_database.py": """
        import os, pytest
        async def own_database():
            dsn = os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
            yield dsn
    """,
    "_fleet.py": """
        import os, pytest
        def fleet():
            return os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    """,
    "_purge.py": """
        import os
        def purge():
            if os.environ.get("LOOM_PG_DSN"):
                return os.environ["LOOM_PG_DSN"]
    """,
    "test_pg_shared.py": """
        import os, pytest
        @pytest.fixture
        def pg_authority():
            return os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
        class Team:
            pass
        def test_reads(pg_authority):
            pass
    """,
}

_CASES = {
    "own_database": (
        """
        from tests.integration._pg_database import own_database
        async def test_x():
            async with own_database():
                pass
        """,
        "whole",
    ),
    "imported_fixture": (
        """
        from tests.integration.test_pg_shared import pg_authority
        def test_x(pg_authority):
            pass
        """,
        "whole",
    ),
    "imported_helper_class": (
        """
        from tests.integration.test_pg_shared import Team
        def test_x():
            Team()
        """,
        None,
    ),
    "health_skip": (
        """
        import pytest
        def test_x(client):
            if client.get("/v1/health").json().get("storage_authority") != "postgres":
                pytest.skip("needs the Postgres authority")
        """,
        "case",
    ),
    "pg_enabled_skip": (
        """
        import pytest
        from server.core import pg
        def test_x():
            if not pg.enabled():
                pytest.skip("needs the Postgres authority")
        """,
        "case",
    ),
    "pg_enabled_else_skip": (
        """
        import pytest
        from server.core import pg
        def test_x():
            if pg.enabled():
                pass
            else:
                pytest.skip("needs the Postgres authority")
        """,
        "case",
    ),
    "authority_else_skip": (
        """
        import pytest
        from server.settings import settings
        def test_x():
            if settings.storage_authority == "postgres":
                pass
            else:
                pytest.skip("needs the Postgres authority")
        """,
        "case",
    ),
    "dsn_else_skip": (
        """
        import os, pytest
        def test_x():
            if os.environ.get("LOOM_PG_DSN"):
                pass
            else:
                pytest.skip("LOOM_PG_DSN not set")
        """,
        "whole",
    ),
    "clickhouse_else_skip": (
        """
        import pytest
        from server.core import pg
        def test_x():
            if not pg.enabled():
                pass
            else:
                pytest.skip("ClickHouse only")
        """,
        None,
    ),
    "named_mark": (
        """
        import pytest
        from server.core import pg
        PG_ONLY = pytest.mark.skipif(not pg.enabled(), reason="needs the Postgres authority")
        @PG_ONLY
        def test_x():
            pass
        def test_clickhouse():
            pass
        """,
        "case",
    ),
    "parametrized_named_mark": (
        """
        import pytest
        from server.core import pg
        PG_ONLY = pytest.mark.skipif(not pg.enabled(), reason="needs the Postgres authority")
        @pytest.mark.parametrize("x", [pytest.param(1, marks=PG_ONLY), 2])
        def test_x(x):
            pass
        """,
        "case",
    ),
    "pytestmark_named_mark": (
        """
        import pytest
        from server.core import pg
        PG_ONLY = pytest.mark.skipif(not pg.enabled(), reason="needs the Postgres authority")
        pytestmark = [PG_ONLY]
        def test_x():
            pass
        """,
        "whole",
    ),
    "module_level_skip": (
        """
        import pytest
        from server.core import pg
        if not pg.enabled():
            pytest.skip("needs the Postgres authority", allow_module_level=True)
        def test_x():
            pass
        """,
        "whole",
    ),
    "environment_skipif": (
        """
        import os, pytest
        @pytest.mark.skipif(
            os.environ.get("LOOM_STORAGE_AUTHORITY") != "postgres", reason="Postgres only"
        )
        def test_x():
            pass
        """,
        "case",
    ),
    "clickhouse_only_skip": (
        """
        import os, pytest
        @pytest.mark.skipif(
            os.environ.get("LOOM_STORAGE_AUTHORITY") == "postgres", reason="ClickHouse only"
        )
        def test_x():
            pass
        """,
        None,
    ),
    "re_exported_fixture": (
        """
        from tests.integration import test_pg_shared as shared
        pg_authority = shared.pg_authority
        def test_x(pg_authority):
            pass
        """,
        "whole",
    ),
    "helper_module_fixture": (
        """
        import pytest
        from tests.integration._fleet import fleet
        @pytest.fixture
        def nodes():
            return fleet()
        def test_x(nodes):
            pass
        """,
        "whole",
    ),
    "dsn_set_for_a_child": (
        '''
        """Sets LOOM_PG_DSN for nothing."""
        import os
        def test_x():
            env = {**os.environ, "LOOM_PG_DSN": ""}
            env.update(LOOM_ROUTER_PG_DSN="")
        ''',
        None,
    ),
    "dsn_read_without_a_skip": (
        """
        from tests.integration._purge import purge
        def test_x():
            purge()
        """,
        None,
    ),
}


def _tree(tmp_path: Path, test_file: str, named: list[str]) -> Path:
    integration = tmp_path / "tests" / "integration"
    integration.mkdir(parents=True)
    for name, text in {**_HELPERS, "test_x.py": test_file}.items():
        (integration / name).write_text(textwrap.dedent(text).lstrip())
    run = "pytest -q tests/integration/test_pg_shared.py " + " ".join(named)
    workflow = {"jobs": {JOB: {"env": {}, "steps": [{"run": run}]}}}
    (tmp_path / ".github" / "workflows").mkdir(parents=True)
    (tmp_path / ".github/workflows/ci.yml").write_text(yaml.safe_dump(workflow))
    return tmp_path


@pytest.mark.parametrize("shape", sorted(_CASES))
def test_the_census_rules(tmp_path, shape):
    source, expected = _CASES[shape]
    root = _tree(tmp_path, source, [])
    path = "tests/integration/test_x.py"
    reported = {"whole": [path], "case": [f"{path}::test_x"], None: []}[expected]
    assert missing_files(root) + missing_cases(root) == reported


@pytest.mark.parametrize("shape", ["health_skip", "pg_enabled_skip", "environment_skipif"])
def test_a_case_named_by_node_id_is_covered(tmp_path, shape):
    root = _tree(tmp_path, _CASES[shape][0], ["tests/integration/test_x.py::test_x"])
    assert missing_cases(root) == []


def test_a_whole_file_named_by_one_node_id_is_reported(tmp_path):
    root = _tree(tmp_path, _CASES["own_database"][0], ["tests/integration/test_x.py::test_x"])
    assert missing_files(root) == ["tests/integration/test_x.py"]


def test_a_path_after_a_comment_in_a_folded_step_is_not_named(tmp_path):
    root = _tree(tmp_path, _CASES["own_database"][0], [])
    workflow = f"""
        jobs:
          {JOB}:
            steps:
              - run: >-
                  pytest -q
                  tests/integration/test_pg_shared.py
                  # tests/integration/test_x.py
                  tests/integration/test_x.py::test_x
    """
    (root / ".github/workflows/ci.yml").write_text(textwrap.dedent(workflow))
    assert named_in_job(root) == ({"tests/integration/test_pg_shared.py"}, set())
    assert missing_files(root) == ["tests/integration/test_x.py"]
