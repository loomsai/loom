"""MergeTree engine selection for migrations and runtime tables.

On a fresh install the deployment setting selects the engine. Later runs read
the deployment's migrations ledger so newly created tables follow its layout.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

from server.core.repo_base import _CHClient

if TYPE_CHECKING:
    from clickhouse_connect.driver.client import Client

LEDGER_ENGINE_SQL = (
    "SELECT engine FROM system.tables WHERE database = currentDatabase() AND name = '_migrations'"
)


class LedgerEngineError(ValueError):
    """A ledger layout problem the operator can correct."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def resolve_replicated_mergetree(engine: str | None, configured: bool | None) -> bool:
    """Choose the MergeTree layout from the migrations ledger and deployment setting."""
    if engine is None:
        return configured is True

    if engine == "ReplicatedReplacingMergeTree":
        replicated = True
    elif engine in ("ReplacingMergeTree", "SharedReplacingMergeTree"):
        replicated = False
    else:
        raise LedgerEngineError(f"Unexpected engine for _migrations: {engine}")

    if configured is not None and configured != replicated:
        raise LedgerEngineError(
            f"LOOM_CH_REPLICATED_MERGETREE={configured} conflicts with "
            f"the existing _migrations engine {engine}"
        )
    return replicated


async def deployment_uses_replicated_mergetree(ch: _CHClient, configured: bool | None) -> bool:
    row = await ch.query_one(LEDGER_ENGINE_SQL)
    return resolve_replicated_mergetree(row["engine"] if row else None, configured)


def ledger_uses_replicated_mergetree(ch: Client, configured: bool | None) -> bool:
    rows = ch.query(LEDGER_ENGINE_SQL).result_rows
    engine = rows[0][0] if rows else None
    return resolve_replicated_mergetree(engine, configured)


_MERGETREE_ENGINE = re.compile(
    r"^(?P<clause>[ \t]*ENGINE\s*=\s*)"
    r"(?P<engine>(?:Replacing|Aggregating|Summing)?MergeTree)\b",
    re.MULTILINE,
)


def replicated_mergetree_rewrite(stmt: str) -> str:
    """Use the replicated engine for a MergeTree table created by a migration."""
    if not re.match(r"^\s*CREATE\s+TABLE\b", stmt, re.IGNORECASE):
        return stmt
    return _MERGETREE_ENGINE.sub(r"\g<clause>Replicated\g<engine>", stmt, count=1)
