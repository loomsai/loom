"""The reads of the regression suites a request made under a query tag, in the store
that holds them: the ClickHouse statements logged with the tag, and under the Postgres
authority, where the suites live in Postgres alone and a statement carries no tag, the
calls of `server/knowledge/store/pg_suites.py` made under it. A read of the suites
counts as `suites`, a read of their result sets as `results`, in either store.
"""

from __future__ import annotations

from collections import Counter
from typing import Any

import pytest

from server.core.ch import current_query_tag
from server.knowledge.store import pg_suites

# Each Postgres read, by the ClickHouse table the same read takes under the ClickHouse
# authority.
_PG_READS = {
    "heads": "suites",
    "pinned_cases": "suites",
    "newest_counts": "results",
    "sets_for": "results",
}


def _tagged(logged: str, tag: str) -> bool:
    # A statement digest may follow the tag.
    return logged == tag or logged.startswith(f"{tag} ")


class SuiteReads:
    """Counts the Postgres reads from the moment it is built, for `of` to add to the
    ClickHouse statements."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._pg: Counter[tuple[str, str]] = Counter()
        for name, kind in _PG_READS.items():
            monkeypatch.setattr(pg_suites, name, self._counted(getattr(pg_suites, name), kind))

    def _counted(self, read: Any, kind: str) -> Any:
        async def counted(*args: Any, **kwargs: Any) -> Any:
            self._pg[(current_query_tag(), kind)] += 1
            return await read(*args, **kwargs)

        return counted

    async def of(self, ch: Any, tag: str) -> dict[str, int]:
        """How many reads of the suites and of their result sets ran under `tag`."""
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        rows = await ch.query_all(
            "SELECT countIf(positionCaseInsensitive(query, 'FROM loom.knowledge_suites ') > 0) "
            "AS suites, "
            "countIf(positionCaseInsensitive(query, 'FROM loom.knowledge_suite_results') > 0) "
            "AS results "
            "FROM system.query_log WHERE type = 'QueryFinish' AND query_kind = 'Select' "
            "AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
            params={"tag": tag, "tag_sp": f"{tag} "},
        )
        counts = {kind: int(rows[0][kind]) for kind in ("suites", "results")}
        for (logged, kind), n in self._pg.items():
            if _tagged(logged, tag):
                counts[kind] += n
        return counts
