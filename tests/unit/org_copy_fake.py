"""A fake `boot_copies.walk` for the org table copies `mode_steps.org_copy_step` builds, and
a step's pages run as `mode_steps.run_once` runs them. walk's own reads and cursor are
tests/unit/test_boot_copies.py; the step hands walk's cursor on as it is."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any


class Walk:
    """`boot_copies.walk` over `rows` in the order of `key`, two rows a page, a full page's
    cursor its last key. `calls` holds the client, table, key, columns and partition each
    call named, and `reads` the key each page started past."""

    def __init__(self, rows: list[dict[str, Any]], key: Sequence[str]) -> None:
        self.key = tuple(key)
        self.rows = sorted(rows, key=self._key)
        self.calls: set[tuple[Any, ...]] = set()
        self.reads: list[list[str] | None] = []

    def _key(self, row: dict[str, Any]) -> list[str]:
        return [row[c] for c in self.key]

    async def __call__(
        self,
        ch: Any,
        table: str,
        key: Sequence[str],
        columns: Sequence[str],
        after: str | None,
        *,
        partition: Sequence[str] = (),
    ) -> tuple[list[dict[str, Any]], str | None]:
        self.calls.add((ch, table, tuple(key), tuple(columns), tuple(partition)))
        start = None if after is None else json.loads(after)
        self.reads.append(start)
        found = [r for r in self.rows if start is None or self._key(r) > start][:2]
        return found, json.dumps(self._key(found[-1])) if len(found) == 2 else None


async def run_pages(step: Any, db: Any) -> int:
    """The rows the pages of `step` copy, each page in a transaction of `db`."""
    after, copied = None, 0
    while True:
        read = await step.page(after)
        async with db.transaction() as conn:
            if read.insert is not None:
                copied += await read.insert(conn)
        if read.last is None:
            return copied
        after = read.last
