"""The document secret screen across a rolling upgrade, in process against ClickHouse.

While a replica that does not read held spans serves (the screen's fleet gate closed), a
write under `hold` masks the value as text, marks no passage with a screen reason and
keeps no held row: the older replica reads and searches the stored text as it reads any
text. A rewrite of that text, as the older build writes the text it reads, keeps the mask
as text. Once every replica screens, the same value is held apart behind an unembedded
placeholder.

The fleet gate is answered by the test (`screening.fleet_at`); the mixed-version gate
(`make test-mixed-version`) boots no build that holds a value, so it does not check this.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
import pytest_asyncio

from tests.integration._in_process import stores
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("screen-mv")
CLOUD = "AKIA" + "Q7" * 8
MASK = "[secret removed: cloud_key]"


@pytest_asyncio.fixture
async def fleet(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Callable[[bool], None]]:
    """Call it with whether every live replica screens; the deployment holds values."""
    from server.knowledge.app import screening
    from server.settings import settings

    ready = {"at": False}

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return ready["at"]

    def screens(at: bool) -> None:
        ready["at"] = at
        screening._fleet.clear()

    monkeypatch.setattr(screening, "fleet_at", fleet_at)
    monkeypatch.setattr(settings, "knowledge_secret_policy_default", "hold")
    screens(False)
    async with stores():
        try:
            yield screens
        finally:
            screening._fleet.clear()


async def _write(ns: str, uri: str, text: str) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    await handle_knowledge_upsert(
        KnowledgeUpsertInput(org=ORG, namespace=ns, source_uri=uri, content=text, title="Keys")
    )


def _stored(ch_client: Any, ns: str, uri: str) -> tuple[str, list[tuple[Any, ...]], int]:
    """The live text, each chunk (embedding_dim, hidden_reason, embed_last_error) and the
    count of held rows, read as any build reads them."""
    params = {"org": ORG, "ns": ns, "uri": uri}
    scope = "org = {org:String} AND namespace = {ns:String} AND source_uri = {uri:String}"
    (text,) = ch_client.query(
        f"SELECT content FROM loom.documents FINAL WHERE {scope}", parameters=params
    ).result_rows[0]
    chunks = ch_client.query(
        "SELECT embedding_dim, hidden_reason, embed_last_error FROM loom.chunks "
        f"WHERE {scope} AND doc_version = (SELECT max(doc_version) FROM loom.chunks "
        f"WHERE {scope}) ORDER BY chunk_idx",
        parameters=params,
    ).result_rows
    held = ch_client.query(
        f"SELECT count() FROM loom.knowledge_held_items FINAL WHERE {scope}", parameters=params
    ).result_rows[0][0]
    return text, chunks, held


async def test_before_the_gate_a_value_is_masked_as_text_and_held_once_every_replica_screens(
    ch_client: Any, fleet: Callable[[bool], None]
) -> None:
    from server.knowledge.domain import hidden_text, screen

    ns, uri = f"mv-{uuid.uuid4().hex[:8]}", "docs/keys.md"
    body = f"Rotation notes.\n\nThe staging key is {CLOUD} until Friday.\n"
    await _write(ns, uri, body)
    text, chunks, held = _stored(ch_client, ns, uri)
    assert CLOUD not in text and MASK in text and held == 0
    assert chunks and all(
        dim > 0 and reason not in hidden_text.SCREEN_REASONS and not err
        for dim, reason, err in chunks
    )

    # the older build writes back the text it read, with a line of its own
    await _write(ns, uri, text + "\nAsk the platform team first.\n")
    again, chunks, held = _stored(ch_client, ns, uri)
    assert MASK in again and "platform team" in again and held == 0
    assert all(reason not in hidden_text.SCREEN_REASONS for _, reason, _ in chunks)

    fleet(True)
    await _write(ns, uri, body)
    text, chunks, held = _stored(ch_client, ns, uri)
    assert CLOUD not in text and MASK not in text and held == 1
    assert "[secret held: cloud_key " in text
    secret = [(dim, err) for dim, reason, err in chunks if reason == "secret_held"]
    assert secret and all(
        dim == 0 and err.startswith(screen.HELD_UNEMBEDDED) for dim, err in secret
    )
