"""One read of a registered source for a schema check: its grants, then its metadata.

The source receives a grant check for each declared table and, for the tables the
credential may read, one read of `system.tables` and one of `system.columns`. No data
table is selected and nothing is written. One deadline covers the connection and every
statement, and nothing is retried: the result is what one attempt saw. No circuit
breaker is read or written, so two replicas store the same outcome for the same source
state.

A failure is an answer, never an exception: `read` returns the reason word. The
driver's message names the host and the account, so a failure is logged with its
stage, the exception's type and ClickHouse's code, and never with its text.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping, Sequence
from contextlib import AsyncExitStack
from typing import Any

from clickhouse_connect.driver.exceptions import DatabaseError

from server.core.ch_errors import error_code
from server.core.schema.preflight import ACCESS_DENIED, AUTH_FAILED
from server.knowledge.domain.schema_checks import SourceRead, plain_name
from server.knowledge.store import query_history_remote
from server.settings import settings

log = logging.getLogger(__name__)

_TABLES = """
    SELECT database, name FROM system.tables
    WHERE database IN {dbs:Array(String)} AND name IN {tables:Array(String)}
      AND (database, name) IN {pairs:Array(Tuple(String, String))}
"""
_COLUMNS = """
    SELECT database, table, name, type FROM system.columns
    WHERE database IN {dbs:Array(String)} AND table IN {tables:Array(String)}
      AND (database, table, name) IN {triples:Array(Tuple(String, String, String))}
"""


def grant_sql(database: str, table: str, columns: Sequence[str]) -> str | None:
    """The grant check of one declared table, or None when a name is not a plain
    identifier. A grant check takes no bound parameter, so each name is matched again
    and written in backticks."""
    if not columns or not all(plain_name(n) for n in (database, table, *columns)):
        return None
    listed = ", ".join(f"`{c}`" for c in columns)
    return f"CHECK GRANT SELECT({listed}) ON `{database}`.`{table}`"


def _failed(stage: str, error: BaseException | None, reason: str) -> SourceRead:
    log.warning(
        "schema check source read failed: stage=%s error=%s code=%s reason=%s",
        stage,
        type(error).__name__ if error is not None else "-",
        error_code(error) if error is not None else None,
        reason,
    )
    return SourceRead(failed=reason)


async def read(
    source: Mapping[str, Any], declared: Mapping[tuple[str, str], Sequence[str]]
) -> SourceRead:
    """What the source says of `declared`: each declared (database, table) inside the
    registration's allowlist, with its declared columns. With no declared table the
    source is not contacted. The deadline anywhere is `timeout`."""
    if not declared:
        return SourceRead()
    try:
        async with asyncio.timeout(settings.knowledge_query_history_read_timeout_s):
            return await _read(source, declared)
    except TimeoutError as e:
        return _failed("deadline", e, "timeout")


async def _read(
    source: Mapping[str, Any], declared: Mapping[tuple[str, str], Sequence[str]]
) -> SourceRead:
    async with AsyncExitStack() as stack:
        try:
            client = await stack.enter_async_context(query_history_remote.connection(dict(source)))
        except TimeoutError:
            raise
        except Exception as e:  # noqa: BLE001 — a source that cannot be reached is an outcome of the run
            refused = isinstance(e, DatabaseError) and error_code(e) in AUTH_FAILED
            return _failed("connect", e, "access_refused" if refused else "source_unavailable")
        # Grants before any metadata: a table the credential cannot see must not read
        # as a dropped one.
        granted: set[tuple[str, str]] = set()
        for (database, table), columns in sorted(declared.items()):
            sql = grant_sql(database, table, columns)
            if sql is None:
                return _failed("grants", None, "grants_unreadable")
            try:
                result = await client.query(sql)
                [[cell]] = result.result_rows
            except TimeoutError:
                raise
            except Exception as e:  # noqa: BLE001 — an unread grant is neither drift nor passed
                return _failed("grants", e, "grants_unreadable")
            if str(cell) not in ("0", "1"):
                return _failed("grants", None, "grants_unreadable")
            if str(cell) == "1":
                granted.add((database, table))
        if not granted:
            return SourceRead()
        pairs = sorted(granted)
        names = {
            "dbs": sorted({database for database, _ in pairs}),
            "tables": sorted({table for _, table in pairs}),
        }
        triples = [(*pair, column) for pair in pairs for column in declared[pair]]
        try:
            tables = await client.query(_TABLES, parameters={**names, "pairs": pairs})
            columns_read = await client.query(_COLUMNS, parameters={**names, "triples": triples})
        except TimeoutError:
            raise
        except Exception as e:  # noqa: BLE001 — an unread source is an outcome of the run
            refused = error_code(e) == ACCESS_DENIED
            return _failed("metadata", e, "access_refused" if refused else "source_unavailable")
        return SourceRead(
            granted=frozenset(granted),
            tables=frozenset((str(d), str(t)) for d, t in tables.result_rows),
            columns={(str(d), str(t), str(c)): str(ty) for d, t, c, ty in columns_read.result_rows},
        )
