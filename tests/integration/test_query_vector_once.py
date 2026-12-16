"""memory.search sends its query vector as one prebuilt parameter text: on a real store it
lists the rows, in order and with the scores, that the driver's own formatting of the vector
lists, and the driver formats no vector. In-process against the stores this run reaches
(ClickHouse alone, or with Postgres in the `integration-postgres` job); skips without
LOOM_CH_HOST."""

from __future__ import annotations

import os
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

FACTS = {
    "home_city": "The user lives in Lisbon, near the river",
    "commute": "The user cycles to the office on weekdays",
    "employer": "The user works at a small robotics company",
    "pet": "The user has a grey cat called Miso",
    "language": "The user is learning Portuguese in the evenings",
}


def _listing(out: Any) -> list[tuple[str, float, float]]:
    return [(h.memory_key, h.distance, h.rank_score) for h in out.results]


async def test_a_search_lists_the_same_rows_from_one_vector_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from clickhouse_connect.driver import binding

    from server.core.ch import get_client
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import embed
    from server.memory.app.search.handler import handle_memory_search
    from server.memory.app.write import handle_memory_set

    await get_client().connect()
    org, ns = unique_org("qvec"), f"qvec-{os.urandom(3).hex()}"
    for key, value in FACTS.items():
        await handle_memory_set(
            MemorySetInput(org=org, namespace=ns, agent="a", memory_key=key, value=value)
        )
    search = MemorySearchInput(
        org=org,
        namespace=ns,
        agent="*",
        query="where does the user live and how do they get to work",
        top_k=10,
        auto_touch=False,
        reinforcement_weight=0.0,
    )

    async def every_fact_listed() -> Any:
        out = await handle_memory_search(search)
        return out if {h.memory_key for h in out.results} == set(FACTS) else None

    await eventually(every_fact_listed, description="every fact searchable")

    driver_format = binding.format_bind_value
    formats = 0

    def counted(value: Any, *args: Any, **kwargs: Any) -> Any:
        nonlocal formats
        if isinstance(value, list) and len(value) > 64:
            formats += 1
        return driver_format(value, *args, **kwargs)

    monkeypatch.setattr(binding, "format_bind_value", counted)
    one_text = _listing(await handle_memory_search(search))
    assert formats == 0, f"the driver formatted a vector {formats} times"

    # The vector as a plain list: the driver formats it for each statement that binds it.
    monkeypatch.setattr(embed, "QueryVector", list)
    as_lists = _listing(await handle_memory_search(search))
    assert formats > 1
    assert one_text == as_lists
    assert {key for key, *_ in one_text} == set(FACTS)
