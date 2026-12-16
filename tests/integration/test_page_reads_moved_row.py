"""A page read leaves out a row whose listed version is gone before its text is read.

Under the ClickHouse authority `memory.list` and `memory.inspect` locate their rows
under FINAL without the text and fetch the text by `(memory_id, version)` without it.
The keys are written through a live server; each read runs here, on the same store,
through a client that writes one key's next version through the public op and merges
`loom.memory` after the locate has answered and before the fetch is sent. Skips without
LOOM_BASE_URL and LOOM_CH_HOST (tests/integration/conftest.py), and under the Postgres
authority, where the authority's heads decide what a page serves.
"""

from __future__ import annotations

import functools
from typing import Any

import pytest

from tests.integration.test_keyed_read_relocate import (
    AGENT,
    KEYS,
    MOVED,
    Space,
    _Between,
    _moved,
    _Rows,
)
from tests.integration.test_keyed_read_relocate import space as space  # the fixture

KEPT = [KEYS[0], KEYS[2]]


async def test_memory_list_leaves_out_a_row_rewritten_and_merged_before_its_preview_is_read(
    space: Space, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the page serves the rewritten row with no value, when `rows_read` or
    `truncated` are not those of the located page, or when the next memory.list does not
    list the row at its new version."""
    import server.memory.store as memory_repo
    from server.memory.api.models_crud import MemoryListInput
    from server.memory.app import query

    first = dict(space.wrote)
    moved: list[bool] = []

    async def rewrite_once(located: _Rows) -> None:
        if not moved:
            moved.append(True)
            await space.set(MOVED)
            await space.merged_away(_moved(located))

    between = _Between(space.ch, rewrite_once)
    monkeypatch.setattr(
        memory_repo,
        "list_by_namespace",
        functools.partial(memory_repo.list_by_namespace, ch=between),
    )
    out = await query._handle_memory_list(
        MemoryListInput(org=space.org, namespace=space.ns, agent=AGENT)
    )
    assert (between.locates, between.fetches) == (1, 1)
    assert sorted((e.memory_key, e.value) for e in out.entries) == [
        (key, first[key]["text"]) for key in KEPT
    ]
    assert (out.rows_read, out.truncated) == (3, False)

    r = await space.call("memory.list", {"namespace": space.ns, "agent": AGENT})
    assert r.status_code == 200, r.text
    listed = {e["memory_key"]: e for e in r.json()["entries"]}
    assert sorted(listed) == KEYS
    wrote = space.wrote[MOVED]
    assert wrote["version"] > first[MOVED]["version"]
    assert (listed[MOVED]["version"], listed[MOVED]["value"]) == (wrote["version"], wrote["text"])


async def test_memory_inspect_leaves_out_a_row_rewritten_and_merged_before_its_excerpt_is_read(
    space: Space,
) -> None:
    """Fails when the newest rows hold the rewritten row with an empty excerpt, or when
    the next read does not list it at its new version."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE
    from server.memory.store import inspect as store

    first = dict(space.wrote)
    moved: list[bool] = []

    async def rewrite_once(located: _Rows) -> None:
        if not moved:
            moved.append(True)
            await space.set(MOVED)
            row = _moved(located)
            await space.merged_away({"memory_id": row["id"], "version": row["version"]})

    async def newest(ch: Any) -> dict[str, tuple[int, str]]:
        rows = await store.view_newest(
            space.org, space.ns, "agent", AGENT, "own", scope=WHOLE_NAMESPACE, limit=10, ch=ch
        )
        return {r["memory_key"]: (int(r["version"]), r["excerpt"]) for r in rows}

    between = _Between(space.ch, rewrite_once)
    assert await newest(between) == {
        key: (first[key]["version"], first[key]["text"]) for key in KEPT
    }
    assert (between.locates, between.fetches) == (1, 1)
    wrote = space.wrote[MOVED]
    assert wrote["version"] > first[MOVED]["version"]
    assert (await newest(space.ch))[MOVED] == (wrote["version"], wrote["text"])
