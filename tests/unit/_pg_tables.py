"""The Postgres migrations' SQL in apply order, less the CREATE TABLE of each table a later
file drops: the tables a migrated database holds, for the census tests."""

from __future__ import annotations

import re

from server.core.paths import PG_MIGRATIONS_DIR
from tests.unit.test_migrations_additive import DROPPED_TABLE, _without_comments


def migrated_sql() -> str:
    sql = ""
    for path in sorted(PG_MIGRATIONS_DIR.glob("*.sql")):
        text = path.read_text()
        # Only the CREATEs before the drop go: a later file may create the table again.
        for table in DROPPED_TABLE.findall(_without_comments(text)):
            create = rf"CREATE (?:UNLOGGED )?TABLE IF NOT EXISTS loom\.{table} \(.*?\n\)[^;\n]*;"
            sql = re.sub(create, "", sql, flags=re.S)
        sql += text + "\n"
    return sql
