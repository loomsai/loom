"""`ControlStore` on Postgres: a row of `loom.control_state` per key (the `control_state`
migration in `schemas/pg_migrations`).

The Postgres authority's backend of `server/core/control_state.py`, imported only under
`pg.enabled()` (`control_state.control_state`), so a ClickHouse-authority server opens no
Postgres connection. A write is one statement whose WHERE tests the version and incarnation,
so it lands or it does not and says which: `UPDATE … WHERE key = $1 AND rev = $2 AND gen = $3
RETURNING` for a compare-and-set, `INSERT … ON CONFLICT DO NOTHING RETURNING` for a create and
`DELETE … WHERE key = $1 AND rev = $2 AND gen = $3` for a delete. Each statement is its own
short transaction on the pool (`pg.fetchrow`). Every write is refused past the request's write
deadline.
"""

from __future__ import annotations

import json
import secrets
from typing import Any, Literal

from server.core import pg, write_deadline
from server.core.control_state import Versioned, _body_text

READ = "SELECT key, rev, by, gen, body FROM loom.control_state"
INSERT = (
    "INSERT INTO loom.control_state (key, rev, by, gen, body) "
    "VALUES ($1, 1, $2, $3, $4::text::jsonb) "
    "ON CONFLICT (key) DO NOTHING RETURNING rev"
)
UPDATE = (
    "UPDATE loom.control_state SET rev = rev + 1, by = $4, body = $5::text::jsonb "
    "WHERE key = $1 AND rev = $2 AND gen = $3 RETURNING rev"
)
DELETE = "DELETE FROM loom.control_state WHERE key = $1 AND rev = $2 AND gen = $3 RETURNING rev"


def _versioned(r: Any) -> Versioned:
    body = json.loads(json.dumps(r["body"]))
    return Versioned(str(r["key"]), int(r["rev"]), str(r["gen"]), str(r["by"]), body)


class PgControlState:
    """The Postgres backend of the control-state contract."""

    async def read(self, key: str) -> Versioned | None:
        row = await pg.fetchrow(f"{READ} WHERE key = $1", key)
        return None if row is None else _versioned(row)

    async def read_prefix(self, prefix: str, *, limit: int | None = None) -> list[Versioned]:
        sql = f"{READ} WHERE starts_with(key, $1) ORDER BY key"
        args: list[Any] = [prefix]
        if limit is not None:
            args.append(int(limit))
            sql += f" LIMIT ${len(args)}"
        return [_versioned(r) for r in await pg.fetch(sql, *args)]

    async def create(self, key: str, body: dict[str, Any]) -> int | Literal[False]:
        """1 when this insert made the key, False when a key is there: the insert is one
        statement, its answer is a row (created) or no row (`DO NOTHING` met a key), and an
        error is raised."""
        write_deadline.check("a control-state create")
        row = await pg.fetchrow(
            INSERT, key, secrets.token_hex(8), secrets.token_hex(8), _body_text(body)
        )
        return int(row["rev"]) if row is not None else False

    async def cas(self, key: str, rev: int, gen: str, body: dict[str, Any]) -> bool:
        write_deadline.check("a control-state write")
        row = await pg.fetchrow(UPDATE, key, rev, gen, secrets.token_hex(8), _body_text(body))
        return row is not None

    async def delete_if(self, key: str, rev: int, gen: str) -> bool:
        """Remove the row while it is at `rev` and `gen`; True when it is gone."""
        write_deadline.check("a control-state delete")
        if await pg.fetchrow(DELETE, key, rev, gen) is not None:
            return True
        return await self.read(key) is None
