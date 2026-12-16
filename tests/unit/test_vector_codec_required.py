"""With `vector_codec_required` on, `loom migrate` refuses before any statement while new
vector tables would be created plain, whatever is pending; off, a plain install applies as
before."""

from __future__ import annotations

import functools
import hashlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.core.schema import migrate as mig
from server.core.schema import table_rebuild
from server.core.schema.vector_codec_ddl import CODEC_SETTINGS_SQL, CODED_TABLES
from tests.unit.codec_states import SHAPES, STATES, USABLE, codec_rows

REFUSED_CODECS = [s for s in (*STATES, *SHAPES) if not USABLE[s]]
USABLE_CODECS = [s for s in (*STATES, *SHAPES) if USABLE[s]]
HELD_AT_0 = {"off", "max0", "disallowed1", "bad_bound"}

_MEMORY = """CREATE TABLE IF NOT EXISTS loom.memory_embeddings
(
    `org` LowCardinality(String),
    `embedding` Array(Float32),
    `memory_key_embedding` Array(Float32) DEFAULT []
)
ENGINE = MergeTree ORDER BY org;
"""


class _Database:
    """A ClickHouse with this ledger and these codec settings; records what is sent."""

    def __init__(self, codec: str, ledger: dict[str, str] | None = None) -> None:
        self.codec = codec
        self.ledger = ledger or {}
        self.commands: list[str] = []
        self.inserts: list[tuple] = []

    def query(self, sql: str, *a, **k) -> SimpleNamespace:
        if sql == CODEC_SETTINGS_SQL:
            return SimpleNamespace(result_rows=codec_rows(self.codec, "writable"))
        if "FROM loom._migrations FINAL" in sql and "WHERE" not in sql:
            return SimpleNamespace(result_rows=list(self.ledger.items()))
        return SimpleNamespace(result_rows=[])

    def command(self, sql: str, settings=None) -> None:
        self.commands.append(" ".join(sql.split()))

    def insert(self, *a, **k) -> None:
        self.inserts.append(a)


class _Unleased:
    outcome, held, waited_s = "unleased", False, 0.0

    def renew_if_due(self) -> None: ...

    def release(self) -> None: ...


@pytest.fixture
def journal(tmp_path: Path) -> Path:
    d = tmp_path / "migrations"
    d.mkdir()
    (d / "001_memory.sql").write_text(_MEMORY)
    _name, code_chunks = table_rebuild.find_target("code_chunks")
    (d / "002_code_chunks.sql").write_text(code_chunks + ";\n")
    return d


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_text().encode()).hexdigest()


def _ledger(journal: Path, case: str) -> dict[str, str]:
    """The ledger rows of `case` for the journal as it is."""
    files = sorted(journal.glob("*.sql"))
    if case == "pending":
        return {}
    if case == "partly applied":
        return {files[0].name: _sha(files[0])}
    assert case == "nothing pending", case
    return {f.name: _sha(f) for f in files}


def _baseline_and_renumber(journal: Path) -> dict[str, str]:
    """Rewrite the journal: a baseline replaces 001 and 002, and a file the ledger holds
    as 004 is renumbered to 005, so every pending file is recorded without running.
    Returns the ledger rows."""
    files = sorted(journal.glob("*.sql"))
    ledger = {f.name: _sha(f) for f in files}
    body = "".join(f.read_text() for f in files)
    (journal / "003_baseline.sql").write_text(f"-- loom: baseline covers 2\n{body}")
    for f in files:
        f.unlink()
    extra = journal / "005_extra.sql"
    extra.write_text("SELECT 1;\n")
    ledger["004_extra.sql"] = _sha(extra)
    return ledger


def _main(
    monkeypatch: pytest.MonkeyPatch, ch: _Database, journal: Path, width: int | None, *args: str
) -> int:
    monkeypatch.setattr(mig, "client", lambda: ch)
    monkeypatch.setattr(mig, "_nlp_available", lambda ch: True)
    monkeypatch.setattr(mig, "_install_vector_width", lambda ch: width)
    monkeypatch.setattr(mig, "_dimensions_setting_known", lambda ch: False)
    monkeypatch.setattr(mig, "_sync_settings_accepted", lambda ch: frozenset())
    monkeypatch.setattr(mig, "_acquire_lease", lambda ch: _Unleased())
    return mig.main(["--migrations-dir", str(journal), *args], check_server=False)


@pytest.mark.parametrize("dry", [False, True], ids=["run", "dry-run"])
@pytest.mark.parametrize("codec", REFUSED_CODECS)
def test_a_codec_that_cannot_be_on_refuses_before_any_statement(
    monkeypatch, settings_override, capsys, journal: Path, codec: str, dry: bool
) -> None:
    settings_override(vector_codec_required=True)
    ch = _Database(codec)
    rc = _main(monkeypatch, ch, journal, 1024, *(["--dry-run"] if dry else []))
    err = capsys.readouterr().err
    assert rc == 1
    assert ch.commands == [] and ch.inserts == []
    assert "LOOM_VECTOR_CODEC_REQUIRED is on: vector tables created plain" in err
    if codec in HELD_AT_0:
        assert "settings-profile override" in err
        assert "scripts/ops/vector_codec_rebuild.py" in err


@pytest.mark.parametrize("dry", [False, True], ids=["run", "dry-run"])
@pytest.mark.parametrize(
    "build",
    [
        pytest.param(functools.partial(_ledger, case="pending"), id="pending"),
        pytest.param(functools.partial(_ledger, case="partly applied"), id="partly applied"),
        pytest.param(functools.partial(_ledger, case="nothing pending"), id="nothing pending"),
        pytest.param(_baseline_and_renumber, id="baselined or renamed"),
    ],
)
def test_a_plain_install_refuses_whatever_is_pending(
    monkeypatch,
    settings_override,
    capsys,
    journal: Path,
    build: Callable[[Path], dict[str, str]],
    dry: bool,
) -> None:
    """The flag asserts the install's layout, so it is also the check an operator runs
    before adopting it: `LOOM_VECTOR_CODEC_REQUIRED=true loom migrate --dry-run`."""
    settings_override(vector_codec_required=True)
    ch = _Database("writable", build(journal))
    rc = _main(monkeypatch, ch, journal, None, *(["--dry-run"] if dry else []))
    err = capsys.readouterr().err
    assert rc == 1
    assert ch.commands == [] and ch.inserts == []
    assert "as the install's existing ones are" in err
    assert "scripts/ops/vector_codec_rebuild.py" in err


def test_a_width_the_codec_cannot_take_refuses(
    monkeypatch, settings_override, capsys, journal: Path
) -> None:
    settings_override(vector_codec_required=True)
    ch = _Database("writable")
    assert _main(monkeypatch, ch, journal, 1020) == 1
    assert "width 1020 is not a multiple of 8" in capsys.readouterr().err
    assert ch.commands == [] and ch.inserts == []


def test_status_reads_a_plain_install(monkeypatch, settings_override, journal: Path) -> None:
    settings_override(vector_codec_required=True)
    ch = _Database("off")
    assert _main(monkeypatch, ch, journal, None, "--status") == 0


@pytest.mark.parametrize("codec", USABLE_CODECS)
def test_a_coded_install_applies_every_vector_column_coded(
    monkeypatch, settings_override, journal: Path, codec: str
) -> None:
    settings_override(vector_codec_required=True)
    ch = _Database(codec)
    assert _main(monkeypatch, ch, journal, 1024) == 0
    creates = {
        table: next(c for c in ch.commands if c.startswith("CREATE") and f"loom.{table} (" in c)
        for table in ("memory_embeddings", "code_chunks")
    }
    for table, create in creates.items():
        for column in CODED_TABLES[table][0]:
            assert f"`{column}` Array(BFloat16)" in create, (table, column)
        assert create.count("CODEC(Quantized('rabitq', 1024, 0))") == len(CODED_TABLES[table][0])
    assert {a[1][0][0] for a in ch.inserts} == {f.name for f in journal.glob("*.sql")}


@pytest.mark.parametrize(
    ("build", "recorded"),
    [
        pytest.param(
            functools.partial(_ledger, case="nothing pending"), set(), id="nothing pending"
        ),
        pytest.param(
            _baseline_and_renumber,
            {"003_baseline.sql", "005_extra.sql"},
            id="baselined or renamed",
        ),
    ],
)
def test_a_coded_install_with_no_statement_to_run_passes(
    monkeypatch,
    settings_override,
    capsys,
    journal: Path,
    build: Callable[[Path], dict[str, str]],
    recorded: set[str],
) -> None:
    settings_override(vector_codec_required=True)
    ch = _Database("writable", build(journal))
    assert _main(monkeypatch, ch, journal, 1024) == 0
    assert ch.commands == []
    assert {a[1][0][0] for a in ch.inserts} == recorded
    if recorded:
        out = capsys.readouterr().out
        assert "003_baseline.sql: baseline of a schema this database already has" in out
        assert "005_extra.sql: already ran under an older name" in out


@pytest.mark.parametrize(("codec", "width"), [("off", 1024), ("writable", None)])
def test_off_a_plain_install_applies_as_before(
    monkeypatch, capsys, journal: Path, codec: str, width: int | None
) -> None:
    ch = _Database(codec)
    assert _main(monkeypatch, ch, journal, width) == 0
    out = capsys.readouterr().out
    assert "Quantized" not in " ".join(ch.commands)
    assert len(ch.inserts) == 2
    if width is None:
        assert (
            "as the install's existing ones are; "
            "scripts/ops/vector_codec_rebuild.py codes them in a maintenance window"
        ) in out
