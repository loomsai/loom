"""`memory.move` of a searchable fact writes the fact under its new key.

The destination write is not judged against the row it renames: a move with no `value`
override restates the source's value, and a duplicate check that weighed the source
would merge the write into it, write nothing and leave the move to retire the source
into itself.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import minted_identity, past_rate_limit

_AGENT = "renamer"
_FROM = "facts/source"
_TO = "facts/renamed"
_FACT = "Replica lag on the shared tier follows a merge storm; lower the merge pool."
_OTHER = "The nightly export job writes its parquet files to the cold bucket at two."

# What the destination row draws for itself: its key, id and times.
_OWN = {"memory_key", "memory_id", "version", "created_at", "updated_at", "last_reinforced_at"}


class _Space:
    """One fresh org and namespace, called through the HTTP transport."""

    def __init__(
        self, client: httpx.AsyncClient, me: dict[str, str], ch: Any, authority: str
    ) -> None:
        self.client, self.me, self.ch = client, me, ch
        self.postgres = authority == "postgres"
        self.scope = {"org": me["org"], "namespace": me["namespace"], "agent": _AGENT}

    async def post(self, op: str, **body: Any) -> httpx.Response:
        return await past_rate_limit(
            lambda: self.client.post(f"/v1/{op}", json={**self.scope, **body})
        )

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(op, **body)
        assert r.status_code == 200, (op, r.status_code, r.text)
        out: dict[str, Any] = r.json()
        return out

    def row(self, key: str) -> dict[str, Any]:
        """The key's stored head, every column."""
        rows = list(
            self.ch.query(
                "SELECT * FROM loom.memory FINAL WHERE org = {org:String}"
                " AND namespace = {ns:String} AND memory_key = {key:String}",
                parameters={"org": self.me["org"], "ns": self.me["namespace"], "key": key},
            ).named_results()
        )
        assert len(rows) <= 1, rows
        return dict(rows[0]) if rows else {}

    async def landed(self, key: str, version: int) -> dict[str, Any]:
        """The key's stored head after the `memory.set` that answered `version`. Under the
        Postgres authority a write of a new key answers at its commit and its row reaches
        ClickHouse at the next publication, so the read waits for that version. Under the
        ClickHouse authority the write stored the row, and it is read once."""
        if not self.postgres:
            return self.row(key)

        async def published() -> dict[str, Any]:
            row = self.row(key)
            return row if row.get("version") == version else {}

        return await eventually(
            published, description=f"ClickHouse to hold version {version} of {key}"
        )

    def duplicates_of_themselves(self) -> int:
        return int(
            self.ch.query(
                "SELECT count() FROM loom.memory FINAL WHERE org = {org:String}"
                " AND status = 'duplicate' AND duplicate_of = toString(memory_id)",
                parameters={"org": self.me["org"]},
            ).result_rows[0][0]
        )

    async def found_by_search(self, text: str) -> list[str]:
        """The keys of the hits that hold `text`: one per row that serves it."""
        out = await self.call("memory.search", query=text, limit=10)
        return [h["memory_key"] for h in out["results"] if text in h["content_excerpt"]]


@pytest.fixture
async def space(control_plane_url: str, mint_test_token: Any, ch_client: Any) -> Any:
    me = minted_identity(mint_test_token, "move-rename")
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as client:
        authority = str((await client.get("/v1/health")).json()["storage_authority"])
        yield _Space(client, me, ch_client, authority)


@pytest.mark.parametrize("keep_redirect", [True, False])
async def test_a_moved_semantic_fact_is_served_under_its_new_key(
    space: _Space, keep_redirect: bool
) -> None:
    """Fails when the destination write is merged into the source it renames: no row
    lands under the new key and the source is retired into itself."""
    stored = await space.call(
        "memory.set",
        memory_key=_FROM,
        memory_type="semantic",
        value=_FACT,
        tags=["replica", "merges"],
        entities=["shared-tier"],
        confidence=0.8,
    )
    assert stored["status"] == "active", stored
    source = await space.landed(_FROM, stored["version"])
    assert source["status"] == "active" and str(source["memory_id"]) == stored["memory_id"]

    moved = await space.call("memory.move", from_key=_FROM, to_key=_TO, keep_redirect=keep_redirect)
    assert (moved["from_key"], moved["to_key"]) == (_FROM, _TO)
    assert moved["redirected"] is keep_redirect
    assert moved["memory_id"] and moved["memory_id"] != stored["memory_id"], moved

    # The row under the new key is the source's, field by field, but for what a new row
    # draws for itself.
    dest = space.row(_TO)
    assert dest, "no row under the new key"
    assert str(dest["memory_id"]) == moved["memory_id"]
    assert dest["version"] == moved["version"] and dest["version"] > source["version"]
    for stamp in ("created_at", "updated_at", "last_reinforced_at"):
        assert dest[stamp] >= source[stamp], stamp
    differing = {c for c in dest if c not in _OWN and dest[c] != source[c]}
    assert differing == set(), {c: (source[c], dest[c]) for c in differing}
    assert (dest["status"], dest["duplicate_of"], dest["tombstoned_at"]) == ("active", "", None)

    served = await space.call("memory.get", memory_key=_TO)
    assert served["found"] is True and served["value"] == _FACT, served
    assert served["memory_id"] == moved["memory_id"]
    assert await space.found_by_search(_FACT) == [_TO]

    old = space.row(_FROM)
    assert str(old["memory_id"]) == stored["memory_id"]
    answer = await space.post("memory.get", memory_key=_FROM)
    assert answer.status_code == 200, answer.text
    if keep_redirect:
        assert (old["status"], old["duplicate_of"]) == ("duplicate", moved["memory_id"])
        assert old["tombstoned_at"] is None
        assert answer.json()["found"] is True and answer.json()["canonical_key"] == _TO
        followed = await space.call("memory.get", memory_key=_FROM, follow=True)
        assert followed["memory_id"] == moved["memory_id"] and followed["value"] == _FACT
    else:
        assert old["tombstoned_at"] is not None
        assert answer.json()["found"] is False
    assert space.duplicates_of_themselves() == 0


async def test_a_move_that_restates_a_third_row_redirects_the_source_to_that_row(
    space: _Space,
) -> None:
    """The destination write of a move is still judged against every other row: one that
    restates a third row merges into it, so the old key redirects to that row and the
    value is stored once. Fails when the move is exempt from the whole check (a second
    row holds the value) or when the merge answers anything but the third row."""
    third = await space.call(
        "memory.set", memory_key="facts/third", memory_type="semantic", value=_FACT
    )
    source = await space.call("memory.set", memory_key=_FROM, memory_type="semantic", value=_OTHER)
    assert (third["status"], source["status"]) == ("active", "active")
    before = await space.landed("facts/third", third["version"])

    moved = await space.call("memory.move", from_key=_FROM, to_key=_TO, value=_FACT)
    assert moved["redirected"] is True and moved["memory_id"] == third["memory_id"], moved

    assert space.row(_TO) == {}, "a merge writes no second row for the value"
    old = space.row(_FROM)
    assert (old["status"], old["duplicate_of"]) == ("duplicate", third["memory_id"])
    followed = await space.call("memory.get", memory_key=_FROM, follow=True)
    assert followed["memory_id"] == third["memory_id"] and followed["value"] == _FACT
    after = space.row("facts/third")
    assert (after["status"], after["value"], after["memory_id"]) == (
        "active",
        before["value"],
        before["memory_id"],
    )
    assert await space.found_by_search(_FACT) == ["facts/third"]
    assert space.duplicates_of_themselves() == 0
