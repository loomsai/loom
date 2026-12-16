"""An allowed pair of memories through the server: the exception `conflicts.resolve`
records holds the hash of each side's text, a restatement of that text stays exempt, an
edit of either side is flagged again, and no order of an allow and an edit leaves an
exception that applies to a text the allow did not read."""

from __future__ import annotations

import asyncio
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._eventually import eventually  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("allow-hashes")
FIRST = "Always use 2-space indentation"
SECOND = "Always use 2-space indentation throughout the project"
EDITED = "Always use 2-space indentation throughout the whole project"
_FIELDS = "memory_key_a, memory_key_b, content_sha256_a, content_sha256_b"
_WHERE = "WHERE org = {org:String} AND namespace = {ns:String}"


@pytest.fixture(autouse=True)
async def _ch_connected():
    from server.core.ch import get_client
    from server.embedding import embedder as _embedder_mod

    _embedder_mod.reset()
    ch = get_client()
    await ch.connect()
    yield
    await ch.disconnect()


async def _flagged_pair(agent: Any) -> None:
    """`style` and `style_v2`, each marked as conflicting with the other."""
    # The threshold is loosened so the two texts conflict under any embedder.
    await agent.namespaces.register(owner_email="itest@loom", conflict_threshold=0.60)
    await agent.memory.set("style", FIRST, memory_type="semantic")

    async def indexed() -> Any:
        hits = await agent.memory.search("2-space indentation", memory_type="semantic", top_k=5)
        return hits if any(h.memory_key == "style" for h in hits) else None

    await eventually(indexed, description="the first row's embedding is readable")
    await agent.memory.set("style_v2", SECOND, memory_type="semantic")
    assert await _status(agent) == ("conflicted", "conflicted")


async def _status(agent: Any) -> tuple[str, str]:
    return (
        (await agent.memory.get("style"))["status"],
        (await agent.memory.get("style_v2"))["status"],
    )


async def _allow(agent: Any, key: str) -> dict[str, Any]:
    row = await agent.memory.get(key)
    return await agent.conflicts.resolve(row["memory_id"], "allow", reason="both rules stand")


async def _hash(agent: Any, key: str) -> str:
    return str((await agent.memory.get(key))["content_sha256"])


async def _pairs(namespace: str, *, merged: bool) -> list[tuple[str, str, str, str]]:
    """The namespace's allowed pairs: the live one per key pair, or every row written."""
    from server.core.ch import get_client

    table = "loom.conflict_allowlist FINAL" if merged else "loom.conflict_allowlist"
    live = " AND tombstoned_at IS NULL" if merged else ""
    rows = await get_client().query_all(
        f"SELECT {_FIELDS} FROM {table} {_WHERE}{live}", params={"org": ORG, "ns": namespace}
    )
    return [tuple(str(r[f.strip()]) for f in _FIELDS.split(",")) for r in rows]  # type: ignore[misc]


def _agent(control_plane_url: str, mint_test_token: Any, namespace: str) -> Any:
    from loom import Agent

    tok = mint_test_token(org=ORG, namespaces=[namespace], roles=["admin"])
    return Agent(org=ORG, namespace=namespace, agent="t", base_url=control_plane_url, api_key=tok)


async def test_allow_then_edit_flags_the_pair_again(control_plane_url, mint_test_token) -> None:
    """Fails when the allow records no hash, when a restatement of the allowed text is
    flagged, when an edit of a side stays exempt, or when the allow of the edited pair
    leaves the earlier text's hash."""
    ns = f"bind-{uuid.uuid4().hex[:6]}"
    async with _agent(control_plane_url, mint_test_token, ns) as a:
        await _flagged_pair(a)
        assert (await _allow(a, "style_v2"))["resolved"] is True
        assert await _status(a) == ("active", "active")
        first, second = await _hash(a, "style"), await _hash(a, "style_v2")
        assert await _pairs(ns, merged=True) == [("style", "style_v2", first, second)]
        (listed,) = await a.conflicts.allowlist_list()
        assert listed["bound"] is True
        assert not [field for field in listed if "sha256" in field], "the list serves no hash"

        # The same text again, on either side: the exception covers it.
        await a.memory.set("style_v2", SECOND, memory_type="semantic")
        await a.memory.set("style", FIRST, memory_type="semantic")
        assert await _status(a) == ("active", "active")

        # Another text under the same key was never allowed.
        await a.memory.set("style_v2", EDITED, memory_type="semantic")
        assert await _status(a) == ("conflicted", "conflicted")
        assert len((await a.conflicts.list())["rows"]) == 2

        # Allowed again: no writer holds the earlier two texts, so the pair takes the new.
        assert (await _allow(a, "style"))["resolved"] is True
        assert await _status(a) == ("active", "active")
        edited = await _hash(a, "style_v2")
        assert edited != second
        assert await _pairs(ns, merged=True) == [("style", "style_v2", first, edited)]
        (listed,) = await a.conflicts.allowlist_list()
        assert listed["bound"] is True


async def test_an_allow_racing_an_edit_never_exempts_text_it_did_not_see(
    control_plane_url, mint_test_token
) -> None:
    """Twenty rounds of an allow and an edit of one side started together. Fails when a
    row written for the pair holds no hash or the hash of a text neither read could
    have held, or when a text written after the race is exempt."""

    async def one_round(round_no: int) -> None:
        ns = f"race-{round_no}-{uuid.uuid4().hex[:6]}"
        async with _agent(control_plane_url, mint_test_token, ns) as a:
            await _flagged_pair(a)
            first, before = await _hash(a, "style"), await _hash(a, "style_v2")
            await asyncio.gather(
                _allow(a, "style_v2"), a.memory.set("style_v2", EDITED, memory_type="semantic")
            )
            after = await _hash(a, "style_v2")
            written = await _pairs(ns, merged=False)
            for row in written:
                assert row[:3] == ("style", "style_v2", first), (round_no, row)
                assert row[3] in (before, after), (round_no, row)
            # A third text was read by neither: whatever the race left, it is judged.
            await a.memory.set("style_v2", EDITED + " and its tools", memory_type="semantic")
            assert await _status(a) == ("conflicted", "conflicted"), (round_no, written)

    # Each round has its own namespace; four run at a time.
    gate = asyncio.Semaphore(4)

    async def bounded(round_no: int) -> None:
        async with gate:
            await one_round(round_no)

    await asyncio.gather(*(bounded(round_no) for round_no in range(20)))


async def test_two_allows_of_one_pair_at_once_leave_one_row_with_the_later_hashes(
    control_plane_url, mint_test_token
) -> None:
    """Eight allows at once of a pair that was allowed and then edited, half from each
    side. Fails when two rows are live for the pair, when the live row keeps the earlier
    text's hash, or when a row holds a hash under the other memory's key."""
    ns = f"twice-{uuid.uuid4().hex[:6]}"
    async with _agent(control_plane_url, mint_test_token, ns) as a:
        await _flagged_pair(a)
        assert (await _allow(a, "style"))["resolved"] is True
        first, earlier = await _hash(a, "style"), await _hash(a, "style_v2")
        await a.memory.set("style_v2", EDITED, memory_type="semantic")
        assert await _status(a) == ("conflicted", "conflicted")
        later = await _hash(a, "style_v2")

        outs = await asyncio.gather(*(_allow(a, ("style", "style_v2")[i % 2]) for i in range(8)))
        assert any(o["resolved"] for o in outs)
        assert await _status(a) == ("active", "active")
        assert await _pairs(ns, merged=True) == [("style", "style_v2", first, later)]
        for row in await _pairs(ns, merged=False):
            assert row[:3] == ("style", "style_v2", first) and row[3] in (earlier, later), row
        (listed,) = await a.conflicts.allowlist_list()
        assert listed["bound"] is True
