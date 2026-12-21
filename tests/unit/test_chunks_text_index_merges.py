"""The migration runner's text-index merge step
(`server.core.schema.chunks_text_index_merges`): `loom.chunks`' merge exclusion names its
two text indexes or neither, as `knowledge_text_index_merges` says, and keeps every other
index it names. A non-dry `loom migrate` run sets it after the files, whether or not a
file was pending, with one `ALTER` only when the value differs; a dry run prints the
`ALTER` and sends nothing; `--status` reads nothing of it. The statements run on a live
ClickHouse in tests/integration/test_text_index_merges.py."""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path
from typing import Any

import pytest

from server.core import pg
from server.core.schema import chunks_text_index_merges as step
from server.core.schema import migrate as _migrate
from server.core.schema import mode_views
from server.core.schema.replicated_mergetree import LEDGER_ENGINE_SQL
from server.core.table_settings import ENGINE_SQL, own_setting
from server.settings import settings

OFF = "content_text,context_text"
ON_STATEMENT = (
    "ALTER TABLE loom.chunks MODIFY SETTING exclude_materialize_skip_indexes_on_merge = ''"
)
OFF_STATEMENT = (
    "ALTER TABLE loom.chunks MODIFY SETTING "
    "exclude_materialize_skip_indexes_on_merge = 'content_text,context_text'"
)


def _engine(exclusion: str | None) -> str:
    """`chunks`' engine_full as system.tables answers it, with `exclusion` among its
    other settings; None leaves the clause out."""
    clause = (
        "" if exclusion is None else f"exclude_materialize_skip_indexes_on_merge = '{exclusion}', "
    )
    return (
        "MergeTree PARTITION BY toYYYYMM(created_at) ORDER BY (org, namespace) "
        f"SETTINGS index_granularity = 8192, {clause}non_replicated_deduplication_window = 1000"
    )


class _Result:
    def __init__(self, rows: list[tuple[Any, ...]]) -> None:
        self.result_rows = rows


class _CH:
    """The runner's client: a ledger and `chunks`' engine_full (None: no table); every
    command recorded with its settings, and the reads of the step counted."""

    def __init__(self, ledger: dict[str, str], engine_full: str | None) -> None:
        self.ledger, self.engine_full = ledger, engine_full
        self.commands: list[tuple[str, dict[str, Any] | None]] = []
        self.engine_reads = 0
        self.fail_read: Exception | None = None
        self.fail_alter: Exception | None = None

    def query(self, sql: str, parameters: Any = None, settings: Any = None, **_: Any) -> _Result:
        if sql == ENGINE_SQL:
            assert parameters == {"db": "loom", "t": "chunks"}
            self.engine_reads += 1
            if self.fail_read is not None:
                raise self.fail_read
            return _Result([] if self.engine_full is None else [(self.engine_full,)])
        if sql == LEDGER_ENGINE_SQL:
            return _Result([("ReplacingMergeTree",)])
        if "_migrations" in sql and "WHERE filename" not in sql:
            return _Result(list(self.ledger.items()))
        if sql == mode_views._CHECK:
            return _Result([(0, 0)])
        return _Result([])

    def command(self, stmt: str, settings: Any = None) -> None:
        if stmt.startswith("ALTER TABLE loom.chunks") and self.fail_alter is not None:
            raise self.fail_alter
        self.commands.append((stmt, settings))

    def insert(self, *a: Any, **k: Any) -> None: ...

    def close(self) -> None: ...

    def settings_alters(self) -> list[str]:
        return [stmt for stmt, _ in self.commands if stmt.startswith("ALTER TABLE loom.chunks")]


@pytest.fixture
def merges_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "knowledge_text_index_merges", True)


@pytest.mark.parametrize(
    ("engine_full", "exclusion"),
    [
        (_engine(OFF), OFF),
        (_engine(""), ""),
        (_engine(None), ""),
        ("MergeTree ORDER BY x SETTINGS exclude_materialize_skip_indexes_on_merge = 'a'", "a"),
    ],
)
def test_the_exclusion_is_read_from_engine_full(engine_full: str, exclusion: str) -> None:
    assert step.current(engine_full) == exclusion


def test_an_integer_setting_is_read_from_the_same_clause() -> None:
    assert own_setting(_engine(OFF), "index_granularity") == "8192"
    assert own_setting(_engine(OFF), "index_granularity_bytes") is None


@pytest.mark.parametrize(
    ("value", "off", "on"),
    [
        ("", OFF, ""),
        (OFF, OFF, ""),
        ("context_text", "context_text,content_text", ""),
        ("context_text,content_text", "context_text,content_text", ""),
        # An exclusion of another index stays, in its place, whichever way the setting is.
        ("tags_bloom", "tags_bloom,content_text,context_text", "tags_bloom"),
        (
            "content_text,tags_bloom,context_text",
            "content_text,tags_bloom,context_text",
            "tags_bloom",
        ),
        ("keys_bloom, content_text", "keys_bloom,content_text,context_text", "keys_bloom"),
    ],
)
def test_the_setting_wants_both_indexes_or_neither_and_keeps_the_rest(
    monkeypatch: pytest.MonkeyPatch, value: str, off: str, on: str
) -> None:
    assert step.wanted(value) == off
    monkeypatch.setattr(settings, "knowledge_text_index_merges", True)
    assert step.wanted(value) == on
    assert step.statement("") == ON_STATEMENT


@pytest.mark.parametrize("on", [False, True])
def test_a_table_that_holds_the_wanted_value_gets_no_statement(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], on: bool
) -> None:
    monkeypatch.setattr(settings, "knowledge_text_index_merges", on)
    ch = _CH({}, _engine("" if on else OFF))
    assert step.apply(ch, lambda stmt: {"alter_sync": 3}) == 0
    assert ch.commands == [] and capsys.readouterr().out == ""


def test_a_value_that_differs_is_set_with_one_alter(
    merges_on: None, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = _CH({}, _engine(OFF))
    assert step.apply(ch, lambda stmt: {"alter_sync": 3}) == 0
    assert ch.commands == [(ON_STATEMENT, {"alter_sync": 3})]
    assert "loom.chunks: merges keep the text indexes" in capsys.readouterr().out


def test_turning_it_off_sets_both_indexes_back() -> None:
    ch = _CH({}, _engine(""))
    assert step.apply(ch, lambda stmt: {}) == 0
    assert ch.settings_alters() == [OFF_STATEMENT]


def test_another_index_the_table_leaves_out_stays_through_both_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _CH({}, _engine("embed_input_bloom"))
    assert step.apply(ch, lambda stmt: {}) == 0
    monkeypatch.setattr(settings, "knowledge_text_index_merges", True)
    ch.engine_full = _engine("embed_input_bloom,content_text,context_text")
    assert step.apply(ch, lambda stmt: {}) == 0
    assert ch.settings_alters() == [
        step.statement("embed_input_bloom,content_text,context_text"),
        step.statement("embed_input_bloom"),
    ]


def test_no_table_yet_gets_no_statement(merges_on: None) -> None:
    ch = _CH({}, None)
    assert step.apply(ch, lambda stmt: {}) == 0
    assert ch.commands == []


def test_a_dry_run_prints_the_alter_and_sends_nothing(
    merges_on: None, capsys: pytest.CaptureFixture[str]
) -> None:
    ch = _CH({}, _engine(OFF))
    assert step.apply(ch, lambda stmt: {}, dry=True) == 0
    assert ch.commands == []
    assert f"would send: {ON_STATEMENT}" in capsys.readouterr().out


@pytest.mark.parametrize("failing", ["read", "alter"])
def test_a_failed_read_or_alter_ends_the_step_naming_the_setting(
    merges_on: None,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
    failing: str,
) -> None:
    """The printed line names the error's kind; its text, which can carry the server's
    address, goes to the log."""
    ch = _CH({}, _engine(OFF))
    setattr(ch, f"fail_{failing}", RuntimeError("readonly user"))
    with caplog.at_level(logging.ERROR, logger=step.__name__):
        assert step.apply(ch, lambda stmt: {}) == 1
    err = capsys.readouterr().err
    assert "chunks merge setting not applied (knowledge_text_index_merges): RuntimeError" in err
    assert "readonly user" not in err
    assert "readonly user" in caplog.text


@pytest.fixture
def mig_dir(tmp_path: Path) -> Path:
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "000_init.sql").write_text("CREATE TABLE a (x Int8) ENGINE = Memory;\n")
    (d / "010_two.sql").write_text("ALTER TABLE a ADD COLUMN y Int8;\n")
    return d


def _ledger(d: Path, *, pending: bool) -> dict[str, str]:
    files = sorted(d.glob("*.sql"))[: -1 if pending else None]
    return {f.name: hashlib.sha256(f.read_text().encode()).hexdigest() for f in files}


class _Lease:
    outcome, held, waited_s = "held", True, 0.0

    def __init__(self, ch: _CH) -> None:
        self.ch = ch
        ch.commands.append(("lease", None))

    def renew_if_due(self) -> None: ...

    def release(self) -> None:
        self.ch.commands.append(("released", None))


@pytest.fixture
def run(monkeypatch: pytest.MonkeyPatch, mig_dir: Path):
    """`loom migrate` with `args` on `ch`, under the ClickHouse authority."""
    monkeypatch.setattr(_migrate, "_nlp_available", lambda ch: True)
    monkeypatch.setattr(_migrate, "_codec_settings", lambda ch: _migrate.NO_CODEC)
    monkeypatch.setattr(_migrate, "_acquire_lease", _Lease)
    monkeypatch.setattr(pg, "enabled", lambda: False)

    def go(ch: _CH, *args: str) -> int:
        monkeypatch.setattr(_migrate, "client", lambda **_: ch)
        return _migrate.main(["--migrations-dir", str(mig_dir), *args], check_server=False)

    return go


def test_a_run_with_nothing_pending_sets_the_value(merges_on: None, run, mig_dir: Path) -> None:
    ch = _CH(_ledger(mig_dir, pending=False), _engine(OFF))
    assert run(ch) == 0
    assert ch.settings_alters() == [ON_STATEMENT]


def test_a_run_that_applies_files_sets_the_value_after_them_outside_the_lease(
    merges_on: None, run, mig_dir: Path
) -> None:
    ch = _CH(_ledger(mig_dir, pending=True), _engine(OFF))
    assert run(ch) == 0
    sent = [stmt for stmt, _ in ch.commands]
    assert sent == ["lease", "ALTER TABLE a ADD COLUMN y Int8", "released", ON_STATEMENT]


def test_a_rerun_sends_nothing(merges_on: None, run, mig_dir: Path) -> None:
    ch = _CH(_ledger(mig_dir, pending=False), _engine(""))
    assert run(ch) == 0
    assert ch.commands == []


@pytest.mark.parametrize("pending", [False, True])
def test_a_dry_run_prints_the_alter_and_sends_none(
    merges_on: None, run, mig_dir: Path, capsys: pytest.CaptureFixture[str], pending: bool
) -> None:
    ch = _CH(_ledger(mig_dir, pending=pending), _engine(OFF))
    assert run(ch, "--dry-run") == 0
    assert ch.settings_alters() == []
    assert f"would send: {ON_STATEMENT}" in capsys.readouterr().out


def test_status_reads_nothing_of_the_step(merges_on: None, run, mig_dir: Path) -> None:
    ch = _CH(_ledger(mig_dir, pending=False), _engine(OFF))
    assert run(ch, "--status") == 0
    assert ch.engine_reads == 0 and ch.commands == []


def test_a_failed_alter_fails_the_run_and_names_the_setting(
    merges_on: None, run, mig_dir: Path
) -> None:
    ch = _CH(_ledger(mig_dir, pending=False), _engine(OFF))
    ch.fail_alter = RuntimeError("not allowed")
    assert run(ch) == 1
    assert _migrate.FAILED_MIGRATION == "setting:knowledge_text_index_merges"
