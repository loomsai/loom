"""A ClickHouse that sets the block-number columns only at creation refuses the
migrations' `MODIFY SETTING`; the runner then leaves a table that carries them, rebuilds
an empty one in place and lets one with rows keep its layout."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.cli import doctor
from server.core.schema import block_columns as bc
from server.core.schema import migrate as _migrate
from server.core.schema import table_rebuild as tr
from server.storage import retention_state

PAIR = "enable_block_number_column = 1, enable_block_offset_column = 1"
ALTER = f"ALTER TABLE loom.t MODIFY SETTING {PAIR}"
LIVE = """CREATE TABLE loom.t
(
    `k` String,
    `version` UInt64,
    INDEX k_skip k TYPE bloom_filter GRANULARITY 4,
    PROJECTION by_version (SELECT * ORDER BY version)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY k
TTL toDateTime(version) + toIntervalDay(1)
SETTINGS index_granularity = 128, deduplicate_merge_projection_mode = 'rebuild'"""


def _refusal(table: str = "t", setting: str = "") -> DatabaseError:
    """The server's answer, as the driver raises it."""
    names = setting or "`enable_block_number_column` and `enable_block_offset_column`"
    return DatabaseError(
        "Received ClickHouse exception, code: 36, server response: Code: 36. DB::Exception: "
        f"Cannot change {names} for table loom.{table} (72191342-504d-43c0-b44b-26413eb21035): "
        "these settings can be set only when the table is created, and the only allowed "
        "change is to disable both of them at once. Otherwise existing rows may share the "
        "same (`_block_number`, `_block_offset`), so lightweight updates and deletes would "
        "affect more rows than intended. This leads to data loss. Create a new table with "
        "the required settings and copy the data into it. (BAD_ARGUMENTS) "
        "(for url http://localhost:8123)"
    )


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _CH:
    """A server that refuses the pair's ALTER. `tables` is name -> [rows, carries the
    pair]; every command is recorded with the settings sent with it."""

    def __init__(self, tables: dict[str, list[Any]], error: Exception | None = None) -> None:
        self.tables = {name: list(state) for name, state in tables.items()}
        self.error = error or _refusal()
        self.commands: list[str] = []
        self.sent: dict[str, Any] = {}
        self.catalog_reads = 0
        self.race_rows = 0

    def query(
        self, sql: str, parameters: dict[str, Any] | None = None, settings: Any = None
    ) -> _Result:
        if sql == bc.LACKING_SQL:
            self.catalog_reads += 1
            names = (parameters or {})["tables"]
            return _Result([(n,) for n in names if n in self.tables and not self.tables[n][1]])
        if sql.startswith("SHOW CREATE TABLE loom."):
            return _Result([(LIVE,)])
        if "system.tables" in sql:
            return _Result([("k", "")] if (parameters or {})["t"] in self.tables else [])
        if "system.columns" in sql:
            return _Result([("k", "String", "", "", ""), ("version", "UInt64", "", "", "")])
        return _Result([(self.tables[sql.split("FROM loom.", 1)[1].split()[0]][0],)])

    def command(self, stmt: str, settings: Any = None) -> None:
        self.commands.append(" ".join(stmt.split()))
        self.sent[self.commands[-1]] = settings
        if bc.statement_table(stmt):
            raise self.error
        if stmt.startswith("CREATE TABLE loom.t_rebuild"):
            self.tables["t_rebuild"] = [0, PAIR in stmt]
        elif stmt.startswith("EXCHANGE TABLES"):
            self.tables["t"], self.tables["t_rebuild"] = self.tables["t_rebuild"], self.tables["t"]
            self.tables["t_rebuild"][0] += self.race_rows
        elif stmt.startswith("DROP TABLE loom.t_rebuild"):
            self.tables.pop("t_rebuild")


def _no_settings(create: str) -> dict[str, int]:
    return {}


# -- the refusal and the statement ---------------------------------------------


def test_the_servers_refusal_of_the_pair_is_recognised() -> None:
    assert bc.refused(_refusal())


def test_another_bad_argument_is_not_the_refusal() -> None:
    other = DatabaseError(
        "Code: 36. DB::Exception: Setting enable_block_number_column is neither a builtin "
        "setting nor started with the prefix 'SQL_' registered for user-defined settings. "
        "(BAD_ARGUMENTS)"
    )
    assert not bc.refused(other)


def test_another_settings_refusal_is_not_the_refusal() -> None:
    # The same sentence about a setting that is not one of the pair, and about one of them.
    assert not bc.refused(_refusal(setting="`index_granularity`"))
    assert not bc.refused(_refusal(setting="`enable_block_number_column`"))


def test_the_same_text_under_another_code_is_not_the_refusal() -> None:
    assert not bc.refused(DatabaseError(str(_refusal()).replace("Code: 36.", "Code: 48.")))


def test_only_a_statement_that_sets_the_pair_and_nothing_else_is_matched() -> None:
    assert bc.statement_table(ALTER) == "t"
    assert bc.statement_table(f"alter table loom.t\n  modify setting {PAIR}") == "t"
    assert bc.statement_table(f"{ALTER}, index_granularity = 1") is None
    assert bc.statement_table(ALTER.replace(" = 1", " = 0")) is None
    assert bc.statement_table("ALTER TABLE loom.t MODIFY SETTING index_granularity = 1") is None
    assert (
        bc.statement_table("ALTER TABLE loom.t MODIFY SETTING enable_block_number_column = 1")
        is None
    )


def test_the_migrations_set_the_pair_on_seven_tables() -> None:
    assert bc.declared_tables() == [
        "memory",
        "memory_embeddings",
        "agent_events",
        "agent_events_private",
        "conversations",
        "documents",
        "memory_versions",
    ]


def test_the_pair_goes_last_among_the_settings_where_the_alter_puts_it() -> None:
    assert bc.with_columns(LIVE) == f"{LIVE}, {PAIR}"
    commented = f"{LIVE}\nCOMMENT 'SETTINGS x = 1'"
    assert bc.with_columns(commented) == f"{LIVE}, {PAIR}\nCOMMENT 'SETTINGS x = 1'"
    bare = LIVE.rsplit("\n", 1)[0]
    assert bc.with_columns(bare) == f"{bare}\nSETTINGS {PAIR}"


# -- the three states of a table -----------------------------------------------


def test_a_table_that_carries_the_pair_is_left_alone() -> None:
    ch = _CH({"t": [5, True]})
    assert "nothing to do" in bc.apply(ch, "t", _no_settings)
    assert ch.commands == []


def test_an_empty_table_is_exchanged_for_a_twin_of_its_own_ddl_with_the_pair() -> None:
    ch = _CH({"t": [0, False]})
    sent = {"allow_experimental_statistics": 1}
    assert "rebuilt in place" in bc.apply(ch, "t", lambda create: sent)
    create = " ".join(tr.twin_statement(f"{LIVE}, {PAIR}", "t", "t_rebuild").split())
    assert ch.commands == [
        create,
        "EXCHANGE TABLES loom.t AND loom.t_rebuild",
        "DROP TABLE loom.t_rebuild SYNC",
    ]
    assert ch.sent[create] == sent
    assert ch.tables == {"t": [0, True]}


def test_a_table_with_rows_keeps_its_layout_and_says_so() -> None:
    ch = _CH({"t": [7, False]})
    said = bc.apply(ch, "t", _no_settings)
    assert "loom.t holds 7 rows and keeps its layout" in said and "loom doctor" in said
    assert ch.commands == [] and ch.tables == {"t": [7, False]}


def test_the_twin_a_stopped_boot_left_is_dropped_and_made_again() -> None:
    ch = _CH({"t": [0, False], "t_rebuild": [0, True]})
    bc.apply(ch, "t", _no_settings)
    assert [c.split(" (")[0] for c in ch.commands] == [
        "DROP TABLE loom.t_rebuild SYNC",
        "CREATE TABLE loom.t_rebuild",
        "EXCHANGE TABLES loom.t AND loom.t_rebuild",
        "DROP TABLE loom.t_rebuild SYNC",
    ]
    assert ch.tables == {"t": [0, True]}


def test_a_twin_with_rows_is_an_operator_run_and_stops_the_file() -> None:
    ch = _CH({"t": [0, False], "t_rebuild": [3, True]})
    with pytest.raises(tr.RebuildBlocked, match="in progress"):
        bc.apply(ch, "t", _no_settings)
    assert ch.commands == []


def test_a_write_that_races_the_exchange_is_moved_into_the_new_table() -> None:
    ch = _CH({"t": [0, False]})
    ch.race_rows = 2
    bc.apply(ch, "t", _no_settings)
    assert (
        "INSERT INTO loom.t (`k`, `version`) SELECT `k`, `version` FROM loom.t_rebuild"
        in ch.commands
    )


def test_a_rebuild_that_leaves_the_table_without_the_pair_fails_the_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH({"t": [0, False]})
    monkeypatch.setattr(bc, "with_columns", lambda ddl: ddl)
    with pytest.raises(RuntimeError, match="still lacks"):
        bc.apply(ch, "t", _no_settings)


def test_on_chdb_a_table_with_rows_is_copied_into_the_twin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "storage", "chdb")
    ch = _CH({"t": [7, False]})
    assert "rebuilt in place" in bc.apply(ch, "t", _no_settings)
    copy = "INSERT INTO loom.t_rebuild (`k`, `version`) SELECT `k`, `version` FROM loom.t"
    assert ch.commands.index(copy) < ch.commands.index("EXCHANGE TABLES loom.t AND loom.t_rebuild")


def test_on_chdb_the_old_table_a_boot_stopped_after_its_exchange_left_is_dropped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "storage", "chdb")
    ch = _CH({"t": [7, True], "t_rebuild": [7, False]})
    assert "loom.t_rebuild, is dropped" in bc.apply(ch, "t", _no_settings)
    assert ch.commands == ["DROP TABLE loom.t_rebuild SYNC"]
    assert ch.tables == {"t": [7, True]}


def test_on_a_server_a_twin_beside_a_table_that_carries_the_pair_is_left() -> None:
    # There it is the operator tool's, or the empty table of a stopped boot.
    ch = _CH({"t": [7, True], "t_rebuild": [7, False]})
    bc.apply(ch, "t", _no_settings)
    assert ch.commands == [] and "t_rebuild" in ch.tables


def test_on_chdb_a_twin_that_carries_the_pair_is_left(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "storage", "chdb")
    ch = _CH({"t": [7, True], "t_rebuild": [7, True]})
    bc.apply(ch, "t", _no_settings)
    assert ch.commands == []


# -- the runner ----------------------------------------------------------------

BEFORE = "ALTER TABLE loom.t ADD COLUMN IF NOT EXISTS extra UInt8"
AFTER = "ALTER TABLE loom.t MODIFY SETTING non_replicated_deduplication_window = 1000"


def _file(tmp_path: Path) -> Path:
    path = tmp_path / "999_settings.sql"
    path.write_text(f"-- why\n{BEFORE};\n{ALTER};\n\n-- and why\n{AFTER};\n")
    return path


def test_the_refused_statement_keeps_its_place_and_the_rest_of_the_file_applies(
    tmp_path: Path,
) -> None:
    ch = _CH({"t": [0, False]})
    _migrate._apply_file(ch, _file(tmp_path), dry=False)
    assert [c.split(" (")[0] for c in ch.commands] == [
        BEFORE,
        ALTER,
        "CREATE TABLE loom.t_rebuild",
        "EXCHANGE TABLES loom.t AND loom.t_rebuild",
        "DROP TABLE loom.t_rebuild SYNC",
        AFTER,
    ]
    assert ch.tables == {"t": [0, True]}


def test_a_table_with_rows_does_not_stop_the_file(tmp_path: Path) -> None:
    ch = _CH({"t": [7, False]})
    _migrate._apply_file(ch, _file(tmp_path), dry=False)
    assert ch.commands == [BEFORE, ALTER, AFTER]


def test_a_server_that_accepts_the_statement_is_asked_nothing_else(tmp_path: Path) -> None:
    class Accepting(_CH):
        def command(self, stmt: str, settings: Any = None) -> None:
            self.commands.append(" ".join(stmt.split()))

    ch = Accepting({"t": [7, False]})
    _migrate._apply_file(ch, _file(tmp_path), dry=False)
    assert ch.commands == [BEFORE, ALTER, AFTER] and ch.catalog_reads == 0


def test_any_other_error_of_the_statement_fails_the_file(tmp_path: Path) -> None:
    ch = _CH({"t": [0, False]}, error=_refusal(setting="`enable_block_number_column`"))
    with pytest.raises(DatabaseError, match="Cannot change"):
        _migrate._apply_file(ch, _file(tmp_path), dry=False)
    assert ch.commands == [BEFORE, ALTER] and ch.catalog_reads == 0


def test_the_twin_is_created_with_the_settings_a_files_create_gets() -> None:
    codec = _migrate.CodecSettings({"enable_quantized_codec": (False, True)})
    stem = "CREATE TABLE loom.x (`s` String MATERIALIZED stem('en', k))"
    coded = "CREATE TABLE loom.x (`e` Array(BFloat16) CODEC(Quantized('rabitq', 8, 0)))"
    nlp = "allow_experimental_nlp_functions"
    assert _migrate._twin_settings(True, codec, stem) == {nlp: 1}
    assert _migrate._twin_settings(False, codec, stem) == {}
    assert _migrate._twin_settings(True, codec, coded) == {"enable_quantized_codec": 1}


# -- what follows a table that kept its layout -----------------------------------


class _Async:
    def __init__(self, lightweight: str, carriers: list[str]) -> None:
        self.lightweight, self.carriers = lightweight, carriers
        self.catalog_reads = 0

    async def query_one(self, sql: str, params: Any = None) -> dict[str, Any]:
        assert "enable_lightweight_update" in sql
        return {"value": self.lightweight}

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        assert sql == bc.CARRIERS_SQL and params == {"db": "loom"}
        self.catalog_reads += 1
        return [{"name": name} for name in self.carriers]


async def test_a_restamp_patches_only_a_table_that_carries_the_pair() -> None:
    ch = _Async("1", ["memory", "memory_embeddings"])
    tables = await retention_state.lightweight_tables(ch)
    assert tables == {"loom.memory", "loom.memory_embeddings"}
    assert not retention_state.rewrite_path("loom.memory", tables)
    # Created without the columns, and the vector table whatever it carries.
    assert retention_state.rewrite_path("loom.conversations", tables)
    assert retention_state.rewrite_path("loom.memory_embeddings", tables)


async def test_a_server_without_lightweight_updates_patches_no_table() -> None:
    ch = _Async("0", ["memory"])
    assert await retention_state.lightweight_tables(ch) == frozenset()
    assert ch.catalog_reads == 0


def test_the_doctor_names_a_table_that_kept_its_layout(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, dict[str, Any]]] = []

    def rows(_settings: Any, sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
        asked.append((sql, params))
        return [{"name": "conversations"}, {"name": "documents"}]

    monkeypatch.setattr(doctor, "_doctor_ch_query", rows)
    name, grade, detail = doctor._doctor_block_columns_check(SimpleNamespace())
    assert (name, grade) == ("block_number_columns", doctor.WARN)
    assert detail.startswith("loom.conversations, loom.documents: without the block-number columns")
    # Either cause leaves a table in the list, so the line names both.
    assert "`loom migrate` sets them where a migration is pending" in detail
    assert "ALTER UPDATE mutation" in detail
    assert asked == [
        (
            bc.LACKING_SQL + " FORMAT JSONEachRow",
            {"db": "loom", "tables": bc.declared_tables()},
        )
    ]


def test_the_doctor_passes_when_every_table_carries_the_pair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doctor, "_doctor_ch_query", lambda *_: [])
    assert doctor._doctor_block_columns_check(SimpleNamespace())[1] == doctor.PASS


def test_the_doctor_line_warns_on_an_unreadable_catalog_and_is_skipped_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def boom(*_: object) -> list[dict[str, str]]:
        raise ConnectionError("down")

    monkeypatch.setattr(doctor, "_doctor_ch_query", boom)
    assert doctor._doctor_block_columns_check(SimpleNamespace())[1] == doctor.WARN
    assert "block_number_columns" in [n for n, _, _ in doctor._doctor_ch_read_checks(None)]
