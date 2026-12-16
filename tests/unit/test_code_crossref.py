"""crossref pass: registration regexes, df-damped confidence, row shaping."""

from __future__ import annotations

import re

import pytest

from server.code.domain.extract import crossref as x
from server.code.store.index import CodeRepo
from tests.unit.ch_fake import RecordingCH


def test_registration_regex_matches_real_shapes() -> None:
    reg = re.compile(x._REGISTRATION_RE)
    samples = {
        'factory.registerFunction<FunctionArrayJoin>("arrayJoin");': "arrayJoin",
        'factory.registerFunction("least", ...);': "least",
        'factory.registerAlias("visitParamHas", "simpleJSONHas");': "visitParamHas",
        'factory.registerStorage("Log", create);': "Log",
        'registerTableFunction("remote", ...)': "remote",
    }
    for text, want in samples.items():
        m = reg.search(text)
        assert m and m.group(1) == want, text
    # a registration without a string literal is not a whitelist entry FOR
    # THIS regex — the name-constant leg covers it (the dominant modern
    # form registers as registerFunction<Impl>(documentation)).
    assert reg.search("factory.registerFunction<FunctionFoo>(documentation);") is None
    nc = re.compile(x._NAME_CONST_RE)
    assert nc.search('static constexpr auto name = "arrayJoin";').group(1) == "arrayJoin"
    assert (
        nc.search('struct NameLeast { static constexpr auto name = "least"; };').group(1) == "least"
    )


def test_settings_regexes() -> None:
    assert (
        re.search(x._SETTINGS_DECL_RE, "DECLARE(UInt64, max_threads, 0, ...)").group(1)
        == "max_threads"
    )
    assert (
        re.search(
            x._SETTINGS_ALIAS_RE,
            "DECLARE_WITH_ALIAS(Bool, allow_experimental_analyzer, true, d, 0, enable_analyzer)",
        ).group(1)
        == "enable_analyzer"
    )


def test_sql_token_regexes() -> None:
    assert re.findall(x._SQL_CALL_RE, "SELECT arrayJoin([1]), count() FROM t") == [
        "arrayJoin",
        "count",
    ]
    assert re.findall(
        x._SQL_SETTING_RE, "SET max_threads = 4; SELECT 1 SETTINGS enable_analyzer=1"
    ) == [
        "max_threads",
        "enable_analyzer",
    ]


class _FakeStore:
    """Answers the whitelist read then the use read; records what is written."""

    def __init__(self, reg_rows, use_rows):
        self._reg_rows = reg_rows
        self._use_rows = use_rows
        self.reads: list[tuple[str, tuple]] = []
        self.written: list[x.CrossrefLink] = []

    async def crossref_registrations(self, org, ns, **patterns):
        self.reads.append(("registrations", (org, ns, patterns)))
        return self._reg_rows

    async def crossref_test_uses(self, org, ns, names, **patterns):
        self.reads.append(("uses", (org, ns, names, patterns)))
        return self._use_rows

    async def write_crossref_links(self, org, ns, links):
        self.written.extend(links)


@pytest.mark.asyncio
async def test_pass_writes_damped_rows() -> None:
    reg = [
        {"name": "arrayJoin", "path": "src/Functions/array/arrayJoin.cpp"},
        {"name": "max_threads", "path": "src/Core/Settings.cpp"},
        {"name": "toString", "path": "src/Functions/toString.cpp"},
    ]
    uses = [
        {"test_path": "tests/queries/0_stateless/a.sql", "names": ["arrayJoin", "toString"]},
        {"test_path": "tests/queries/0_stateless/b.sql", "names": ["toString", "max_threads"]},
    ]
    store = _FakeStore(reg, uses)
    res = await x.run_crossref_pass(store, "o", "n")
    assert res.registrations == 3 and res.test_files_linked == 2
    rows = {(r.src_path, r.test_path): r for r in store.written}
    a = rows[("src/Functions/array/arrayJoin.cpp", "tests/queries/0_stateless/a.sql")]
    assert a.evidence == "arrayJoin"
    # df=1 -> 0.9; toString appears in both files (df=2) -> damped below 0.9
    assert a.confidence == 0.9
    t = rows[("src/Functions/toString.cpp", "tests/queries/0_stateless/b.sql")]
    assert t.confidence < 0.9
    # the use read is asked for exactly the whitelisted names
    assert store.reads[1][1][2] == ["arrayJoin", "max_threads", "toString"]


@pytest.mark.asyncio
async def test_empty_whitelist_is_a_noop() -> None:
    store = _FakeStore([], [])
    res = await x.run_crossref_pass(store, "o", "n")
    assert res.rows_written == 0 and not store.written
    assert [kind for kind, _ in store.reads] == ["registrations"], "no whitelist, no use read"


@pytest.mark.asyncio
async def test_the_store_reads_live_chunks_of_the_namespace_with_the_domain_patterns() -> None:
    ch = RecordingCH().on(
        "FROM loom.code_chunks",
        [{"name": "arrayJoin", "path": "src/Functions/array/arrayJoin.cpp"}],
        times=1,
    )
    ch.on("FROM loom.code_chunks", [])
    repo = CodeRepo(ch)
    res = await x.run_crossref_pass(repo, "o", "n")
    assert res.registrations == 1
    reg, use = ch.statements("FROM loom.code_chunks")
    reg_sql, reg_params = reg.sql, reg.params
    use_sql, use_params = use.sql, use.params
    for sql in (reg_sql, use_sql):
        assert "loom.code_chunks FINAL" in sql
        assert sql.count("tombstoned_at IS NULL") == sql.count("loom.code_chunks FINAL")
        assert sql.count("org = {org:String} AND namespace = {ns:String}") == sql.count(
            "loom.code_chunks FINAL"
        )
    assert reg_sql.count("loom.code_chunks FINAL") == 4
    assert use_sql.count("loom.code_chunks FINAL") == 2
    assert reg_params == {
        "org": "o",
        "ns": "n",
        "min_len": x._MIN_NAME_LEN,
        "reg_re": x._REGISTRATION_RE,
        "name_re": x._NAME_CONST_RE,
        "decl_re": x._SETTINGS_DECL_RE,
        "alias_re": x._SETTINGS_ALIAS_RE,
    }
    assert use_params == {
        "org": "o",
        "ns": "n",
        "names": ["arrayJoin"],
        "call_re": x._SQL_CALL_RE,
        "set_re": x._SQL_SETTING_RE,
    }


@pytest.mark.asyncio
async def test_the_store_writes_content_reference_rows_in_batches() -> None:
    ch = RecordingCH()
    repo = CodeRepo(ch)
    links = [
        x.CrossrefLink(f"src/f{i}.cpp", f"tests/queries/t{i}.sql", 0.9, "name") for i in range(5001)
    ]
    await repo.write_crossref_links("o", "n", links)
    inserts = [c for c in ch.calls if c.kind == "insert"]
    assert [(c.table, len(c.rows)) for c in inserts] == [
        ("loom.code_test_map", 5000),
        ("loom.code_test_map", 1),
    ]
    row = inserts[0].rows[0]
    assert (row["org"], row["namespace"], row["method"]) == ("o", "n", "content_reference")
    assert (row["src_path"], row["test_path"], row["confidence"], row["evidence"]) == (
        "src/f0.cpp",
        "tests/queries/t0.sql",
        0.9,
        "name",
    )
    await repo.write_crossref_links("o", "n", [])
    assert len([c for c in ch.calls if c.kind == "insert"]) == 2, "no links, no insert"
