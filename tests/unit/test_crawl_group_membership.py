"""A crawl's group membership rows: a turn writes the groups it reaches and tombstones
the stale ones in parts of at most its bound, whatever earlier turns stored."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.domain.source_crawl import Expansion
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import crawl_publication

_SOURCE = KnowledgeSource(
    org="org",
    namespace="team",
    name="workspace",
    kind="gdrive",
    source_id="a8895a80-d41c-4515-8c89-57fc1f7b4994",
    config={},
    credential_mode="crawl",
    access="mirrored",
    mirror="acl-team",
)


class _Rows:
    """The table's live groups, as FINAL reads them."""

    def __init__(self, live: set[str]) -> None:
        self.live = set(live)
        self.writes: list[list[dict[str, Any]]] = []

    async def query_all(self, _sql: str, params: dict[str, Any], **_k: Any) -> list[dict]:
        left = sorted(self.live - set(params["found"]))
        return [{"group": group} for group in left[: params["limit"]]]

    async def insert(self, _table: str, rows: list[dict[str, Any]]) -> None:
        self.writes.append(rows)
        for row in rows:
            (self.live.discard if row["deleted"] else self.live.add)(row["group"])


@pytest.mark.asyncio
async def test_stale_groups_over_the_bound_are_tombstoned_over_turns(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def version(*_a: Any) -> int:
        return 1

    monkeypatch.setattr(crawl_publication, "next_version", version)
    # An earlier turn, under a higher bound, stored five groups; the selection now
    # reaches one of them, and the bound is two.
    rows = _Rows({f"g{n}@example.com" for n in range(5)})
    expansion = Expansion("customer", (), (("g0@example.com", ("one@example.com",)),))
    now = datetime.now(UTC)
    with pytest.raises(ValueError, match="stale groups left"):
        await crawl_publication.groups(_SOURCE, expansion, now, maximum=2, ch=rows)
    # The reached group stays live and two stale ones are tombstoned.
    (first,) = rows.writes
    assert [row["group"] for row in first if not row["deleted"]] == ["g0@example.com"]
    assert sum(row["deleted"] for row in first) == 2 and len(rows.live) == 3
    await crawl_publication.groups(_SOURCE, expansion, now, maximum=2, ch=rows)
    assert rows.live == {"g0@example.com"}
