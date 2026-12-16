"""A migration waits for its ALTERs and mutations: the wait settings each
statement kind carries, and the polling of system.mutations that keeps a file whose
mutation failed or never finished out of the ledger and makes a rerun wait on that
mutation instead of issuing the statement again."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from server.core.ch_names import qualify
from server.core.paths import MIGRATIONS_DIR
from server.core.schema import migrate as mig
from server.core.schema import migrate_mutations as mm
from server.core.schema.journal import split_statements

ALL = frozenset(mig._SYNC_SETTINGS)


@pytest.mark.parametrize(
    ("stmt", "want"),
    [
        ("ALTER TABLE loom.t ADD COLUMN c UInt8 DEFAULT 0", {"alter_sync": 2}),
        ("ALTER TABLE loom.t MODIFY SETTING index_granularity = 256", {"alter_sync": 2}),
        (
            "ALTER TABLE loom.t MATERIALIZE COLUMN c",
            {"alter_sync": 2, "mutations_sync": 2},
        ),
        ("ALTER TABLE loom.t MODIFY COLUMN c UInt16", {"alter_sync": 2, "mutations_sync": 2}),
        (
            "alter table loom.t\n  update c = 1 where c = 0",
            {"alter_sync": 2, "mutations_sync": 2},
        ),
        ("DELETE FROM loom.t WHERE c = 0", {"lightweight_deletes_sync": 2}),
        ("OPTIMIZE TABLE loom.t FINAL", {"alter_sync": 2, "optimize_throw_if_noop": 0}),
        ("CREATE TABLE IF NOT EXISTS loom.t (c UInt8) ENGINE = MergeTree ORDER BY c", {}),
        ("INSERT INTO loom.t SELECT 1", {}),
    ],
)
def test_wait_settings_by_statement_kind(stmt: str, want: dict[str, int]) -> None:
    assert mig._sync_settings(stmt, ALL) == want


@pytest.mark.parametrize(
    ("stmt", "want"),
    [
        ("ALTER TABLE loom.t MATERIALIZE INDEX idx", {"alter_sync": 3, "mutations_sync": 0}),
        ("ALTER TABLE loom.t DELETE WHERE c = 0", {"alter_sync": 3, "mutations_sync": 0}),
        ("DELETE FROM loom.t WHERE c = 0", {"lightweight_deletes_sync": 0}),
    ],
)
def test_a_polled_statement_does_not_wait_for_its_mutation(stmt: str, want: dict[str, int]) -> None:
    assert mig.polled_table(stmt) == "t"
    assert mig.SyncPolicy(ALL, 3).settings_for(stmt, polled=True) == want


@pytest.mark.parametrize(
    "stmt",
    [
        "ALTER TABLE loom.t ADD INDEX i c TYPE minmax",
        "ALTER TABLE loom_telemetry.t UPDATE c = 1 WHERE 1",
        "CREATE TABLE loom.t (c UInt8) ENGINE = MergeTree ORDER BY c",
        "OPTIMIZE TABLE loom.t FINAL",
    ],
)
def test_other_statements_are_not_polled(stmt: str) -> None:
    assert mig.polled_table(stmt) is None


def test_only_accepted_settings_are_sent() -> None:
    stmt = "ALTER TABLE loom.t MATERIALIZE COLUMN c"
    assert mig._sync_settings(stmt, frozenset({"mutations_sync"})) == {"mutations_sync": 2}
    assert mig._sync_settings(stmt, frozenset()) == {}


class _SettingsCH:
    def __init__(self, rows=None, error: str | None = None) -> None:
        self.rows, self.error, self.sql = rows or [], error, ""

    def query(self, sql: str, *a, **k):
        self.sql = sql
        if self.error:
            raise RuntimeError(self.error)
        return SimpleNamespace(result_rows=self.rows)


def test_probe_keeps_changeable_settings_and_names_the_rest(capsys) -> None:
    ch = _SettingsCH(rows=[("alter_sync",), ("mutations_sync",), ("optimize_throw_if_noop",)])
    got = mig._sync_settings_accepted(ch)
    assert got == {"alter_sync", "mutations_sync", "optimize_throw_if_noop"}
    assert "system.settings" in ch.sql and "readonly = 0" in ch.sql
    assert (
        "not sent (unknown or readonly here): lightweight_deletes_sync" in capsys.readouterr().out
    )
    assert mig._sync_settings_accepted(_SettingsCH(error="Code: 497.")) == frozenset()


def test_apply_file_attaches_wait_settings_next_to_the_others(tmp_path: Path) -> None:
    f = tmp_path / "1999_x.sql"
    f.write_text(
        "ALTER TABLE loom.memory_embeddings MATERIALIZE COLUMN c;\n\n"
        "OPTIMIZE TABLE loom.t FINAL;\n\n"
        "CREATE TABLE IF NOT EXISTS loom.t (c UInt8) ENGINE = MergeTree ORDER BY c;\n"
    )
    calls: list[dict | None] = []

    class CH:
        def command(self, sql, settings=None):
            calls.append(settings)

    mig._apply_file(CH(), f, dry=False, nlp_ok=True, sync=mig.SyncPolicy(ALL))
    assert calls == [
        {"allow_experimental_nlp_functions": 1, "alter_sync": 2, "mutations_sync": 2},
        {"alter_sync": 2, "optimize_throw_if_noop": 0},
        None,
    ]


@pytest.mark.parametrize(
    ("command", "formatted", "want"),
    [
        # The formatter puts two spaces after UPDATE; the command one.
        (
            "(UPDATE v = 'x' WHERE id IN (1, 2))",
            "ALTER TABLE loom.t (UPDATE  v = 'x' WHERE id IN (1, 2))",
            True,
        ),
        ("MATERIALIZE INDEX idx", "ALTER TABLE loom.t (MATERIALIZE INDEX idx)", True),
        ("(UPDATE _row_exists = 0 WHERE c = 0)", "DELETE FROM loom.t WHERE c = 0", True),
        ("(UPDATE _row_exists = 0 WHERE c = 1)", "DELETE FROM loom.t WHERE c = 0", False),
        # An erasure lightweight delete holds the predicate, and more.
        (
            "(UPDATE _row_exists = 0 WHERE (c = 0) AND ('erasure:ab' = 'erasure:ab'))",
            "DELETE FROM loom.t WHERE c = 0",
            False,
        ),
        (
            "(DELETE WHERE (org = 'o') AND ('erasure:ab' = 'erasure:ab'))",
            "ALTER TABLE loom.t (DELETE WHERE org = 'o')",
            False,
        ),
    ],
)
def test_a_command_matches_its_formatted_statement(command, formatted, want) -> None:
    assert mm.matches(command, formatted) is want


@pytest.mark.parametrize(
    ("command", "formatted", "want"),
    [
        ("(MATERIALIZE INDEX a)", "ALTER TABLE loom.t (MATERIALIZE INDEX a)", True),
        ("MATERIALIZE INDEX a", "ALTER TABLE loom.t (MATERIALIZE INDEX a)", True),
        (
            "(MATERIALIZE INDEX a), (MATERIALIZE INDEX b)",
            "ALTER TABLE loom.t (MATERIALIZE INDEX a), (MATERIALIZE INDEX b)",
            True,
        ),
        # Part of the statement: an earlier version of it, which is issued again.
        (
            "(MATERIALIZE INDEX a)",
            "ALTER TABLE loom.t (MATERIALIZE INDEX a), (MATERIALIZE INDEX b)",
            False,
        ),
        # The server leaves the metadata command out, so the statement is issued again.
        (
            "(MATERIALIZE INDEX i)",
            "ALTER TABLE loom.t (ADD INDEX IF NOT EXISTS i v TYPE minmax GRANULARITY 1), "
            "(MATERIALIZE INDEX i)",
            False,
        ),
        ("(UPDATE _row_exists = 0 WHERE c = 0)", "DELETE FROM loom.t WHERE c = 0", True),
        ("(UPDATE _row_exists = 0 WHERE c = 1)", "DELETE FROM loom.t WHERE c = 0", False),
    ],
)
def test_before_issuing_only_the_whole_statement_counts(command, formatted, want) -> None:
    assert mm.is_whole(command, formatted) is want


# -- a fake ClickHouse with system.mutations and a clock ------------------------------


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


@dataclass
class _Mutation:
    id: str
    table: str
    command: str
    created: float
    runs_for: float | None = 0.0  # None: never finishes
    reason: str = ""
    shows_after: float = 0.0
    # replica -> seconds it runs there; replicas not named take `runs_for`
    on_replica: dict[str, float | None] = field(default_factory=dict)


def _commands(rest: str) -> list[str]:
    """The comma-separated commands of an ALTER, each in parentheses."""
    return [f"({c})" for c in re.split(r",\s*(?=MATERIALIZE )", rest)]


def _command_of(stmt: str) -> str | None:
    """system.mutations.command for a statement, spaced as the server spaces it."""
    one = " ".join(stmt.split())
    if m := re.match(r"DELETE FROM \w+\.\w+ WHERE (.*)", one, re.I):
        return f"(UPDATE _row_exists = 0 WHERE {m.group(1)})"
    if m := re.match(r"ALTER TABLE \w+\.\w+ ((?:UPDATE|DELETE|MATERIALIZE) .*)", one, re.I):
        return ", ".join(_commands(m.group(1)))
    return None  # MODIFY COLUMN … DEFAULT and the like start no mutation


def _formatted(stmt: str) -> str:
    one = " ".join(stmt.split())
    if m := re.match(r"(ALTER TABLE \w+\.\w+) (.*)", one):
        return f"{m.group(1)} {', '.join(_commands(m.group(2).replace('UPDATE ', 'UPDATE  ')))}"
    return one


class _CH:
    """Statements by text and the mutations they start, the ledger, and the ids the
    runner waited on."""

    def __init__(self, clock: _Clock, *, runs_for: float | None = 0.0) -> None:
        self.clock, self.runs_for = clock, runs_for
        self.mutations: list[_Mutation] = []
        self.recorded: list[str] = []
        self.commands: list[tuple[str, dict | None]] = []
        self.reads: list[tuple[float, str, dict | None]] = []
        self.waited: list[tuple[str, list[str]]] = []
        self.replicas = ["r1"]
        self.down: set[str] = set()
        self.cluster_known = True
        self.next_id = 1
        self.shows_after = 0.0
        self.engine: str | None = None  # None: system.tables shows no row

    def start(self, table: str, command: str, **kw) -> _Mutation:
        m = _Mutation(f"{self.next_id:010d}", table, command, self.clock.t, **kw)
        self.next_id += 1
        self.mutations.append(m)
        return m

    def command(self, sql: str, settings=None):
        self.commands.append((sql, settings))
        table = mig.polled_table(sql)
        # The real client names the configured database, and the server keeps it so.
        if table and (command := _command_of(qualify(sql))):
            self.start(table, command, runs_for=self.runs_for, shows_after=self.shows_after)

    def insert(self, table: str, rows, column_names=None):
        if table == "loom._migrations":
            self.recorded.append(rows[0][0])

    def _rows(self, sql: str, params: dict, settings: dict | None) -> list[tuple]:
        if "clusterAllReplicas" in sql:
            if not self.cluster_known:
                raise RuntimeError("Code: 701. Requested cluster 'c' not found")
            if self.down and not (settings or {}).get("skip_unavailable_shards"):
                raise RuntimeError("Code: 279. All connection tries failed")
            replicas = [r for r in self.replicas if r not in self.down]
        else:
            replicas = self.replicas[:1]
        out = []
        for m in self.mutations:
            if m.table != params["table"] or self.clock.t < m.created + m.shows_after:
                continue
            for r in replicas:
                runs = m.on_replica.get(r, m.runs_for)
                done = runs is not None and self.clock.t >= m.created + runs and not m.reason
                out.append((m.id, m.command, done, m.reason, 0 if done else 1))
        return out

    def query(self, sql: str, parameters=None, settings=None):
        params = parameters or {}
        if "formatQuerySingleLine" in sql:
            return SimpleNamespace(result_rows=[(_formatted(params["q"]),)])
        if "system.mutations" in sql:
            self.reads.append((self.clock.t, sql, settings))
            return SimpleNamespace(result_rows=self._rows(sql, params, settings))
        if sql.startswith("SELECT engine, toString(uuid)") and self.engine:
            return SimpleNamespace(result_rows=[(self.engine, "u", 0)])
        return SimpleNamespace(result_rows=[])  # probes, the ledger belt

    def issued(self, needle: str) -> int:
        return sum(1 for sql, _ in self.commands if needle in sql)


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    c = _Clock()
    monkeypatch.setattr(mm, "time", SimpleNamespace(monotonic=c.monotonic, sleep=c.sleep))
    return c


@pytest.fixture
def run(monkeypatch, tmp_path: Path):
    """Run one file through the apply path: (ch, text, wait_s, level) -> rc."""
    from server.settings import settings

    monkeypatch.setattr(mig, "_nlp_available", lambda ch: True)
    monkeypatch.setattr(mig, "_codec_settings", lambda ch: mig.NO_CODEC)
    monkeypatch.setattr(mig, "_sync_settings_accepted", lambda ch: ALL)
    wait = mm.FileMutations._wait

    def recorded_wait(self, table, ids):
        self.ch.waited.append((table, list(ids)))
        wait(self, table, ids)

    monkeypatch.setattr(mm.FileMutations, "_wait", recorded_wait)

    def go(ch: _CH, text: str, *, wait_s: float = 30, level: int = 2, cluster: str = "") -> int:
        monkeypatch.setattr(settings, "migrate_mutation_wait_s", wait_s)
        monkeypatch.setattr(settings, "ch_cluster", cluster)
        monkeypatch.setattr(mig, "_sync_level", lambda ch: level)
        f = tmp_path / "1999_mut.sql"
        f.write_text(text)
        return mig._apply_pending(ch, [f], dry=False, lease=None)

    return go


UPDATE = "ALTER TABLE loom.t UPDATE v = 'x' WHERE id IN (1, 2);\n"


def _also_starts(ch: _CH, *commands: str) -> None:
    """Have `ch` start each of `commands` on loom.t just before the statement's own
    mutation: another writer's, after the runner's read before issuing."""
    own = ch.command

    def command(sql, settings=None):
        for c in commands:
            ch.start("t", c, runs_for=None, reason="Code: 241.")
        own(sql, settings)

    ch.command = command


def test_the_statements_mutation_is_waited_on(clock, run) -> None:
    ch = _CH(clock, runs_for=3.0)
    assert run(ch, UPDATE) == 0
    assert ch.waited == [("t", ["0000000001"])]
    assert ch.commands[0][1] == {"alter_sync": 2, "mutations_sync": 0}
    assert ch.recorded == ["1999_mut.sql"] and clock.t >= 3.0


def test_a_named_database_and_a_subquery_still_match(clock, run, monkeypatch) -> None:
    from server.settings import settings

    monkeypatch.setattr(settings, "ch_database", "acme")
    ch = _CH(clock, runs_for=3.0)
    text = "ALTER TABLE loom.t UPDATE v = 'x' WHERE id IN (SELECT id FROM loom.x);\n"
    assert run(ch, text) == 0
    assert "acme.x" in ch.mutations[0].command
    assert ch.waited == [("t", ["0000000001"])] and clock.t >= 3.0


def test_another_writers_mutation_on_the_table_is_not_the_statements(clock, run) -> None:
    """An erasure mutation that shows first, and has failed, is not waited on; the
    statement's own mutation, seen a little later, is."""
    ch = _CH(clock, runs_for=0.0)
    _also_starts(ch, "(DELETE WHERE ('erasure:ab' = 'erasure:ab'))")
    ch.shows_after = 0.5
    assert run(ch, UPDATE) == 0
    assert ch.waited == [("t", ["0000000002"])]
    assert ch.recorded == ["1999_mut.sql"]


def test_a_delete_from_waits_on_the_mutation_of_its_predicate(clock, run) -> None:
    ch = _CH(clock)
    _also_starts(
        ch,
        "(UPDATE _row_exists = 0 WHERE c = 1)",
        "(UPDATE _row_exists = 0 WHERE (c = 0) AND ('erasure:ab' = 'erasure:ab'))",
    )
    ch.shows_after = 0.5
    assert run(ch, "DELETE FROM loom.t WHERE c = 0;\n") == 0
    assert ch.commands[0][1] == {"lightweight_deletes_sync": 0}
    assert ch.waited == [("t", ["0000000003"])]


def test_a_rerun_waits_on_the_mutation_the_timed_out_run_started(clock, run, capsys) -> None:
    text = UPDATE + "\nALTER TABLE loom.t ADD COLUMN w UInt8;\n"
    ch = _CH(clock, runs_for=50.0)
    assert run(ch, text, wait_s=20) == 1
    assert ch.recorded == [] and ch.waited == [("t", ["0000000001"])]
    assert "the next run waits on them" in capsys.readouterr().err
    assert run(ch, text, wait_s=20) == 1  # still running: nothing issued again
    assert ch.issued("UPDATE") == 1 and len(ch.mutations) == 1
    assert run(ch, text, wait_s=60) == 0
    assert ch.issued("UPDATE") == 1 and len(ch.mutations) == 1
    assert ch.issued("ADD COLUMN w") == 1 and ch.recorded == ["1999_mut.sql"]


def test_a_done_mutation_of_the_statement_does_not_stop_it(clock, run) -> None:
    ch = _CH(clock)
    ch.start("t", "(UPDATE v = 'x' WHERE id IN (1, 2))")
    assert run(ch, UPDATE) == 0
    assert ch.issued("UPDATE") == 1 and ch.waited == [("t", ["0000000002"])]


def test_a_running_mutation_of_part_of_the_statement_does_not_stop_it(clock, run) -> None:
    """A file edited after its run timed out: the running mutation of its first
    command is not the edited statement's, which is issued."""
    ch = _CH(clock)
    ch.start("t", "(MATERIALIZE INDEX a)", runs_for=None)
    assert run(ch, "ALTER TABLE loom.t MATERIALIZE INDEX a, MATERIALIZE INDEX b;\n") == 0
    assert ch.issued("MATERIALIZE INDEX b") == 1
    assert ch.waited == [("t", ["0000000002"])] and ch.recorded == ["1999_mut.sql"]


def test_a_failed_mutation_of_the_statement_stops_the_file_unissued(clock, run, capsys) -> None:
    ch = _CH(clock)
    ch.start(
        "t", "(UPDATE v = 'x' WHERE id IN (1, 2))", runs_for=None, reason="Code: 6. Cannot parse"
    )
    assert run(ch, UPDATE) == 1
    assert ch.issued("UPDATE") == 0 and ch.recorded == []
    err = capsys.readouterr().err
    assert "✗ 1999_mut.sql: MutationError" in err and "Cannot parse" in err
    assert "KILL MUTATION" in err


def test_a_mutation_that_vanishes_while_waited_on_fails_the_file(clock, run, capsys) -> None:
    ch = _CH(clock, runs_for=None)
    orig = ch._rows

    def killed_after_a_while(sql, params, settings):
        if clock.t > 1.0:
            ch.mutations.clear()
        return orig(sql, params, settings)

    ch._rows = killed_after_a_while
    assert run(ch, UPDATE) == 1 and ch.recorded == []
    assert "no longer listed" in capsys.readouterr().err


def test_the_second_mutating_statement_waits_for_the_first(clock, run) -> None:
    ch = _CH(clock, runs_for=5.0)
    issued_at: list[float] = []
    orig = ch.command

    def command(sql, settings=None):
        issued_at.append(clock.t)
        orig(sql, settings)

    ch.command = command
    text = UPDATE + "\nALTER TABLE loom.t MATERIALIZE INDEX idx;\n"
    assert run(ch, text) == 0
    assert issued_at[1] >= issued_at[0] + 5.0
    assert ch.waited == [("t", ["0000000001"]), ("t", ["0000000002"])]


def test_the_wait_starts_at_the_files_first_wait(clock, run) -> None:
    """Time the statements before the first mutation took is not taken off the wait."""
    ch = _CH(clock, runs_for=8.0)
    orig = ch.command

    def slow_insert(sql, settings=None):
        if sql.startswith("INSERT"):
            clock.t += 25.0
        orig(sql, settings)

    ch.command = slow_insert
    text = "INSERT INTO loom.t SELECT 1;\n\n" + UPDATE
    assert run(ch, text, wait_s=10) == 0
    assert ch.recorded == ["1999_mut.sql"]


def test_a_statement_with_no_mutation_reads_for_the_grace_and_goes_on(clock, run) -> None:
    ch = _CH(clock)
    ch.start("t", "(UPDATE v = 'old' WHERE 1)", runs_for=None)  # pending before the file
    assert run(ch, "ALTER TABLE loom.t MODIFY COLUMN version UInt64 DEFAULT 0;\n") == 0
    reads = [t for t, _, _ in ch.reads]
    # before issuing, the four looks, then the read before the record
    assert reads == [0.0, 0.0, 0.25, 0.75, 1.75, 2.0]
    assert ch.waited == [] and ch.recorded == ["1999_mut.sql"]


def test_a_mutation_shown_after_the_grace_is_waited_on_before_the_record(clock, run) -> None:
    ch = _CH(clock, runs_for=6.0)
    ch.shows_after = 1.9  # a replica slower than the looks
    assert run(ch, UPDATE) == 0
    assert ch.waited == [("t", ["0000000001"])]
    assert clock.t >= 6.0 and ch.recorded == ["1999_mut.sql"]


MODIFY = "ALTER TABLE loom.t MODIFY COLUMN version UInt64 DEFAULT 0;\n"


@pytest.mark.parametrize("cluster", ["", "c"])
@pytest.mark.parametrize("engine", ["MergeTree", "ReplacingMergeTree"])
def test_a_statement_on_a_table_that_is_not_replicated_reads_once(
    clock, run, cluster, engine
) -> None:
    ch = _CH(clock)
    ch.engine = engine
    assert run(ch, MODIFY, cluster=cluster) == 0
    assert [t for t, _, _ in ch.reads] == [0.0, 0.0]  # before and after the statement
    assert clock.t == 0.0 and ch.recorded == ["1999_mut.sql"]


def test_a_fresh_installs_metadata_statements_do_not_sleep(clock, run) -> None:
    """The statements of 020, 021, 066 and 071 that start no mutation."""
    stmts = [
        s
        for n in ("020", "021", "066", "071")
        for f in MIGRATIONS_DIR.glob(f"{n}_*.sql")
        for s in split_statements(f.read_text())
        if mig.polled_table(s) and "MATERIALIZE" not in s
    ]
    assert len(stmts) == 12
    ch = _CH(clock)
    ch.engine = "ReplacingMergeTree"
    assert run(ch, "".join(f"{s};\n" for s in stmts)) == 0
    assert clock.t == 0.0 and ch.recorded == ["1999_mut.sql"]


def test_an_update_on_a_table_that_is_not_replicated_is_found_at_once(clock, run) -> None:
    ch = _CH(clock, runs_for=1.0)
    ch.engine = "MergeTree"
    assert run(ch, UPDATE) == 0
    assert ch.waited == [("t", ["0000000001"])]
    # before the statement, the read after it, then the wait's polls
    assert [t for t, _, _ in ch.reads] == [0.0, 0.0, 0.0, 0.5, 1.5]
    assert clock.t == 1.5 and ch.recorded == ["1999_mut.sql"]


def test_the_grace_runs_once_a_file(clock, run) -> None:
    ch = _CH(clock)
    ch.engine = "SharedReplacingMergeTree"
    text = MODIFY + "\nALTER TABLE loom.t MODIFY COLUMN w UInt8 DEFAULT 1;\n"
    assert run(ch, text, cluster="c") == 0
    reads = [t for t, _, _ in ch.reads]
    # the second statement's read before it, its looks, then one read per statement
    assert reads[5:] == [1.75, 1.75, 2.0, 2.5, 3.5, 3.75, 3.75]
    assert clock.t == 3.75 and ch.recorded == ["1999_mut.sql"]


def test_a_replicated_table_keeps_the_looks(clock, run) -> None:
    ch = _CH(clock, runs_for=6.0)
    ch.engine = "ReplicatedReplacingMergeTree"
    ch.shows_after = 1.9  # a replica slower than the looks
    assert run(ch, UPDATE) == 0
    # before the statement, the four looks, then the read before the record
    assert [t for t, _, _ in ch.reads][:6] == [0.0, 0.0, 0.25, 0.75, 1.75, 2.0]
    assert ch.waited == [("t", ["0000000001"])]
    assert clock.t >= 6.0 and ch.recorded == ["1999_mut.sql"]


def test_an_unknown_cluster_is_asked_once_a_file(clock, run) -> None:
    ch = _CH(clock, runs_for=1.0)
    ch.cluster_known = False
    assert run(ch, UPDATE, cluster="c") == 0
    asked = [sql for _, sql, _ in ch.reads if "clusterAllReplicas" in sql]
    assert len(asked) == 1 and len(ch.reads) > 3
    assert ch.waited == [("t", ["0000000001"])] and ch.recorded == ["1999_mut.sql"]


def test_level_3_judges_an_id_on_the_replicas_that_answer(clock, run) -> None:
    ch = _CH(clock, runs_for=1.0)
    ch.replicas, ch.down = ["r1", "r2"], {"r2"}
    assert run(ch, UPDATE, level=3, cluster="c") == 0
    reads = [(sql, s) for _, sql, s in ch.reads]
    assert all("clusterAllReplicas('c', system.mutations)" in sql for sql, _ in reads)
    assert all(s == {"skip_unavailable_shards": 1} for _, s in reads)
    assert ch.recorded == ["1999_mut.sql"]


def test_level_2_waits_for_every_replica(clock, run) -> None:
    ch = _CH(clock, runs_for=1.0)
    ch.replicas = ["r1", "r2"]
    orig = ch.start

    def slow_on_r2(table, command, **kw):
        m = orig(table, command, **kw)
        m.on_replica["r2"] = 8.0
        return m

    ch.start = slow_on_r2
    assert run(ch, UPDATE, level=2, cluster="c") == 0
    assert clock.t >= 8.0
    assert all(s == {"skip_unavailable_shards": 0} for _, _, s in ch.reads)


def test_level_2_fails_the_file_while_a_replica_does_not_answer(clock, run, capsys) -> None:
    ch = _CH(clock, runs_for=1.0)
    ch.replicas, ch.down = ["r1", "r2"], {"r2"}
    assert run(ch, UPDATE, level=2, cluster="c", wait_s=10) == 1
    assert ch.recorded == [] and clock.t >= 10
    assert "system.mutations unreadable" in capsys.readouterr().err


def test_a_read_error_a_retry_cannot_clear_fails_the_file_at_once(clock, run, capsys) -> None:
    ch = _CH(clock)

    def refused(sql, params, settings):
        raise RuntimeError("Code: 497. DB::Exception: Not enough privileges. (ACCESS_DENIED)")

    ch._rows = refused
    assert run(ch, UPDATE) == 1
    assert len(ch.reads) == 1 and clock.t == 0.0
    assert "ACCESS_DENIED" in capsys.readouterr().err


def test_an_unknown_cluster_reads_the_local_table(clock, run) -> None:
    ch = _CH(clock, runs_for=1.0)
    ch.cluster_known = False
    assert run(ch, UPDATE, level=3, cluster="c") == 0
    assert any("FROM system.mutations" in sql for _, sql, _ in ch.reads)
    assert ch.waited == [("t", ["0000000001"])]


def test_tolerate_error_still_skips_and_the_file_records(clock, run) -> None:
    class Refuses(_CH):
        def command(self, sql, settings=None):
            super().command(sql, settings)
            raise RuntimeError("Code: 472. DB::Exception: Setting is readonly. (READONLY_SETTING)")

    ch = Refuses(clock)
    text = (
        "-- loom: tolerate-error 472\nALTER TABLE loom.t MODIFY SETTING index_granularity = 256;\n"
    )
    assert run(ch, text) == 0
    assert ch.recorded == ["1999_mut.sql"]


def test_the_level_is_3_where_the_server_takes_it_and_2_otherwise() -> None:
    class _Level:
        def __init__(self, ok: bool) -> None:
            self.ok = ok

        def query(self, sql, settings=None):
            if settings and settings.get("alter_sync") == 3 and not self.ok:
                raise RuntimeError("Code: 36. BAD_ARGUMENTS")
            return None

    assert mig._sync_level(_Level(True)) == 3
    assert mig._sync_level(_Level(False)) == 2
    policy = mig.SyncPolicy(ALL, 3)
    assert policy.settings_for("ALTER TABLE loom.t MATERIALIZE COLUMN c") == {
        "alter_sync": 3,
        "mutations_sync": 3,
    }
    assert mig.NO_SYNC.settings_for("ALTER TABLE loom.t ADD COLUMN c Int8") == {}
