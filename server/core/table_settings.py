"""A MergeTree setting as one table runs with it: its own, else the server's."""

from __future__ import annotations

import re
from typing import Any

from server.core.ch_names import split_table


async def table_setting(ch: Any, table: str, name: str) -> int:
    """The integer MergeTree setting `name` of `table`: the value its `SETTINGS` clause
    gives, else the server's."""
    db, short = split_table(table)
    row = await ch.query_one(
        "SELECT engine_full FROM system.tables WHERE database = {db:String} AND name = {t:String}",
        params={"db": db, "t": short},
    )
    own = re.search(rf"\b{re.escape(name)} = (\d+)", str((row or {}).get("engine_full")))
    if own:
        return int(own.group(1))
    row = await ch.query_one(
        "SELECT value FROM system.merge_tree_settings WHERE name = {name:String}",
        params={"name": name},
    )
    return int((row or {}).get("value") or 0)
