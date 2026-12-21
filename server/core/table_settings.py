"""A MergeTree setting as one table runs with it: its own, else the server's."""

from __future__ import annotations

import re
from typing import Any

from server.core.ch_names import split_table

# A table's own settings are the `SETTINGS` clause of its `engine_full`.
ENGINE_SQL = (
    "SELECT engine_full FROM system.tables WHERE database = {db:String} AND name = {t:String}"
)


def engine_params(table: str) -> dict[str, str]:
    """The parameters of `ENGINE_SQL` for `table` (`loom.memory`)."""
    db, short = split_table(table)
    return {"db": db, "t": short}


def own_setting(engine_full: str, name: str) -> str | None:
    """The value the `SETTINGS` clause of `engine_full` gives `name`, a string's without
    its quotes; None when the clause does not name it."""
    found = re.search(rf"\b{re.escape(name)} = (?:'([^']*)'|(\d+))", engine_full)
    if found is None:
        return None
    return found[1] if found[1] is not None else found[2]


async def table_setting(ch: Any, table: str, name: str) -> int:
    """The integer MergeTree setting `name` of `table`: the value its `SETTINGS` clause
    gives, else the server's."""
    row = await ch.query_one(ENGINE_SQL, params=engine_params(table))
    own = own_setting(str((row or {}).get("engine_full")), name)
    if own is not None:
        return int(own)
    row = await ch.query_one(
        "SELECT value FROM system.merge_tree_settings WHERE name = {name:String}",
        params={"name": name},
    )
    return int((row or {}).get("value") or 0)
