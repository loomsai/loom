"""The block-number columns of a table, on a ClickHouse that sets them only at creation.

A lightweight UPDATE writes a patch part that names each row by (`_block_number`,
`_block_offset`), which a table stores once `enable_block_number_column` and
`enable_block_offset_column` are 1. Migrations set the pair with `ALTER TABLE …
MODIFY SETTING`. ClickHouse 26.11.16 refuses that statement (code 36), on an empty
table too and on one that carries the pair already: rows written without the columns
would share one (`_block_number`, `_block_offset`), so it takes the settings only in
`CREATE TABLE`.

The runner sends the statement as its file states it. On that refusal, per table:

- it carries both settings: nothing, and the statement counts as applied; on chDB, a
  `<t>_rebuild` without them, which a stopped boot left, is dropped;
- it is empty (a fresh install): a twin with its own DDL plus the two settings is
  exchanged in and the empty table dropped (`table_rebuild.exchange_twin`);
- it holds rows: it keeps its layout and the file records. A boot never copies rows,
  except on chDB (`table_rebuild.copies_at_boot`). The retention restamp, the one
  lightweight UPDATE Loom sends, rewrites that table's parts instead, as it does where
  lightweight updates are off (`retention_state.lightweight_tables`), and `loom doctor`
  names the table.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from server.core.ch_errors import error_code
from server.core.ch_names import database, unqualify
from server.core.paths import MIGRATIONS_DIR
from server.core.schema import table_rebuild
from server.core.schema.journal import sorted_migrations, split_statements

SETTINGS = ("enable_block_number_column", "enable_block_offset_column")
_PAIR = ", ".join(f"{name} = 1" for name in SETTINGS)
# The whole statement: one that sets anything else is not rebuilt from the live DDL.
_STATEMENT = re.compile(
    r"\s*ALTER\s+TABLE\s+loom\.(\w+)\s+MODIFY\s+SETTING\s+"
    + r"\s*,\s*".join(rf"{name}\s*=\s*1" for name in SETTINGS)
    + r"\s*",
    re.IGNORECASE,
)
_BAD_ARGUMENTS = 36
# A row of system.tables carries both settings: per setting, the value its own SETTINGS
# clause gives, else the server's.
_NAMES = ", ".join(f"'{name}'" for name in SETTINGS)
_SERVER_ON = (
    "WITH (SELECT groupArray(name) FROM system.merge_tree_settings "
    f"WHERE name IN ({_NAMES}) AND value IN ('1', 'true')) AS server_on "
)
_CARRIES = (
    r"arrayAll(s -> if(match(engine_full, concat('\\b', s, ' = ')), "
    r"match(engine_full, concat('\\b', s, ' = (1|true)\\b')), has(server_on, s)), "
    f"[{_NAMES}])"
)
# The tables of `tables` that exist without the columns.
LACKING_SQL = (
    f"{_SERVER_ON}SELECT name FROM system.tables WHERE database = {{db:String}} "
    f"AND name IN {{tables:Array(String)}} AND NOT {_CARRIES} ORDER BY name"
)
# Every table of the database that carries them.
CARRIERS_SQL = (
    f"{_SERVER_ON}SELECT name FROM system.tables WHERE database = {{db:String}} AND {_CARRIES}"
)


def statement_table(stmt: str) -> str | None:
    """`x` for `ALTER TABLE loom.x MODIFY SETTING enable_block_number_column = 1,
    enable_block_offset_column = 1` and nothing else, else None."""
    found = _STATEMENT.fullmatch(stmt)
    return found.group(1) if found else None


def refused(error: BaseException) -> bool:
    """Whether `error` is the server saying the two settings are set only at creation.
    BAD_ARGUMENTS is every bad argument's code, and another setting is refused in the
    same sentence, so the text names both settings and the reason."""
    text = str(error)
    return (
        error_code(error) == _BAD_ARGUMENTS
        and all(f"`{name}`" in text for name in SETTINGS)
        and "can be set only when the table is created" in text
    )


def declared_tables(mig_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """The tables whose migrations set the pair, in file order."""
    found = [
        statement_table(stmt)
        for path in sorted_migrations(mig_dir.glob("*.sql"))
        for stmt in split_statements(path.read_text("utf-8"))
    ]
    return list(dict.fromkeys(t for t in found if t))


def carried(ch: Any, table: str) -> bool:
    """Whether `loom.<table>` carries both settings."""
    rows = ch.query(LACKING_SQL, parameters={"db": database(), "tables": [table]}).result_rows
    return not rows


def with_columns(ddl: str) -> str:
    """A table's `SHOW CREATE` text with the pair last among its settings, where
    `MODIFY SETTING` would have put it."""
    lines = ddl.rstrip().splitlines()
    at = max((i for i, line in enumerate(lines) if line.startswith("SETTINGS ")), default=None)
    if at is None:
        return "\n".join([*lines, f"SETTINGS {_PAIR}"])
    lines[at] = f"{lines[at]}, {_PAIR}"
    return "\n".join(lines)


def apply(ch: Any, table: str, create_settings: Callable[[str], dict[str, int]]) -> str:
    """Bring `loom.<table>` as near the refused statement as a boot may, and say which
    of the three states it was in. `create_settings` gives the settings the twin's
    CREATE is sent with."""
    if carried(ch, table):
        twin = table + table_rebuild.TWIN_SUFFIX
        if table_rebuild.copies_at_boot() and not carried(ch, twin):
            # The old table of a boot that stopped after its exchange, with every row.
            # On a server it is empty, or the operator tool's.
            ch.command(f"DROP TABLE loom.{twin} SYNC")
            return (
                f"loom.{table} carries the block-number columns already; the old table a "
                f"stopped boot left, loom.{twin}, is dropped"
            )
        return f"loom.{table} carries the block-number columns already; nothing to do"
    rows = table_rebuild.row_count(ch, table)
    if rows and not table_rebuild.copies_at_boot():
        return (
            f"loom.{table} holds {rows} rows and keeps its layout: this ClickHouse sets the "
            "block-number columns only at creation, so a retention restamp of it rewrites "
            "parts; `loom doctor` names it"
        )
    live = unqualify(str(ch.query(f"SHOW CREATE TABLE loom.{table}").result_rows[0][0]))
    create = table_rebuild.twin_statement(
        with_columns(live), table, table + table_rebuild.TWIN_SUFFIX
    )
    table_rebuild.exchange_twin(ch, table, create, create_settings(create), copy_rows=bool(rows))
    if not carried(ch, table):
        raise RuntimeError(f"loom.{table} was rebuilt and still lacks the block-number columns")
    return f"loom.{table} rebuilt in place with the block-number columns"


def send(
    ch: Any, table: str, issue: Callable[[], None], create_settings: Callable[[str], dict[str, int]]
) -> None:
    """Send the statement that sets the pair on `loom.<table>`; on the refusal, `apply`."""
    try:
        issue()
    except Exception as e:
        if not refused(e):
            raise
        print(f"    ~ {apply(ch, table, create_settings)}")
