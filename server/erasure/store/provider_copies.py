"""Rebuild copies cannot disappear from an erasure's residue accounting.

Admission defers erasures during a provider transition. Its coordinator removes
all copies before reopening. Direct/recovery censuses also fail closed while
any copy remains; they never claim deletion while a snapshot could resurrect it.
No copy is modified here: doing so would invalidate the frozen rebuild recipe.
"""

from collections.abc import Sequence
from typing import Any

from server.core.ch_names import PROVIDER_COPY_NAME, PROVIDER_COPY_PREFIX
from server.core.repo_base import _CHClient
from server.erasure.domain.scopes import SESSION_TABLES, parse_session_scope

# The census key of every copy: copies are named per rebuild, so a receipt sums them under
# one key that does not change from one rebuild to the next.
REBUILD_COPIES = "provider_rebuild_copies"


def fold_census(per_table: dict[str, int]) -> dict[str, int]:
    """A complete census with every rebuild copy's count summed under one key, 0 when
    there is none: a complete census always looked for them."""
    copy_key = f"loom.{PROVIDER_COPY_PREFIX}"
    out = {t: n for t, n in per_table.items() if not t.startswith(copy_key)}
    out[REBUILD_COPIES] = sum(n for t, n in per_table.items() if t.startswith(copy_key))
    return out


async def copy_residue(
    org: str, scope_type: str, scope_value: str | Sequence[str], *, ch: _CHClient
) -> dict[str, int]:
    copies = await ch.query_all(
        "SELECT t.name AS table, groupArray(c.name) AS columns FROM system.tables AS t "
        "INNER JOIN system.columns AS c ON t.database = c.database AND t.name = c.table "
        f"WHERE t.database = currentDatabase() AND startsWith(t.name, '{PROVIDER_COPY_PREFIX}') "
        "GROUP BY t.name"
    )
    residue = {}
    for copy in copies:
        name = str(copy["table"])
        copied = PROVIDER_COPY_NAME.fullmatch(name)
        if not copied:
            raise ValueError("Unknown rebuild copy prevents verified erasure")
        columns = set(copy["columns"])
        params: dict[str, Any] = {}
        predicates = []
        if "org" in columns:
            params["org"] = org
            predicates.append("org = {org:String}")
        if scope_type == "session":
            # A copy holds rows of the one table its name carries, and a session's turns
            # are only in the session tables: a copy of any other holds none of them.
            column = SESSION_TABLES.get(f"loom.{copied.group('table')}")
            if column is None:
                continue
            if {"org", "namespace", column} <= columns:
                session = parse_session_scope(str(scope_value))
                params.update(ns=session.namespace, sid=session.session_id)
                predicates += ["namespace = {ns:String}", f"{column} = {{sid:String}}"]
            # else counted by org, or globally, as below: fails closed
        elif scope_type == "namespace" and "namespace" in columns:
            params["namespaces"] = (
                [scope_value] if isinstance(scope_value, str) else list(scope_value)
            )
            # a code.ask answer copy holds the memory it quoted under memory_namespace
            if "memory_namespace" in columns:
                predicates.append(
                    "(namespace IN {namespaces:Array(String)} "
                    "OR memory_namespace IN {namespaces:Array(String)})"
                )
            else:
                predicates.append("namespace IN {namespaces:Array(String)}")
        elif scope_type == "user_id" and "user_id" in columns:
            params["user_id"] = scope_value
            predicates.append("user_id = {user_id:String}")
        # Unscoped derived caches/rows count globally, conservatively. Count
        # physical rows, including tombstones and obsolete replacing versions.
        where = " AND ".join(predicates) or "1"
        row = await ch.query_one(f"SELECT count() AS n FROM loom.`{name}` WHERE {where}", params)
        if row is None or type(row.get("n")) is not int or row["n"] < 0:
            raise ValueError("Cannot establish rebuild-copy erasure residue")
        residue[f"loom.{name}"] = row["n"]
    return residue
