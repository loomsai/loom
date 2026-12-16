"""A page built from other documents under the Postgres authority, against a server run
with LOOM_STORAGE_AUTHORITY=postgres: the source's revision is committed in Postgres and
published to ClickHouse, and the page built from it is marked; a rebuild naming the new
revision stores nothing and clears the mark.

The links and marks tables are ClickHouse's in both modes; what differs is the document
write that changes the source. A defect these fail on: a source revision committed
through the authority that marks no page (its effects never ran, or ran before the head
was published), and a rebuild that commits a revision or leaves the mark open.

Skipped against a server of the ClickHouse authority.
"""

from __future__ import annotations

import os
from collections.abc import Callable

import httpx
import pytest

from tests.integration._eventually import wait_until
from tests.integration.test_living_documents_built_from import (
    A_TEXT,
    B_TEXT,
    PAGE,
    A,
    B,
    _built,
    _Loom,
)


@pytest.fixture
def loom(control_plane_url: str, mint_test_token: Callable[..., str]) -> _Loom:
    """A namespace with two sources, on a server of the Postgres authority; skips
    otherwise."""
    os.environ.get("LOOM_PG_DSN") or pytest.skip("LOOM_PG_DSN not set")
    health = httpx.get(f"{control_plane_url}/v1/health", timeout=10).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    out = _Loom(control_plane_url, mint_test_token)
    out.write(A, A_TEXT)
    out.write(B, B_TEXT)
    return out


def test_a_source_revision_marks_the_page_under_the_postgres_authority(loom: _Loom) -> None:
    _built(loom)
    revised = loom.write(A, A_TEXT.replace("30", "14"))
    assert (revised["outcome"], revised["revision"]) == ("published", 2)
    wait_until(
        lambda: loom.sources(PAGE)[A][0] == "revised",
        description="the page reads its source revised",
    )
    assert loom.sources(PAGE) == {A: ("revised", 1, 2), B: ("live", 1, 0)}
    (mark,) = loom.source_marks(PAGE)
    assert (mark["section"], mark["state"]) == ("", "revised")
    page_revision = loom.get(PAGE)["revision"]
    rebuilt = _built(loom, a=2)
    assert (rebuilt["outcome"], rebuilt["revision"]) == ("unchanged", page_revision)
    assert [m["mark_id"] for m in rebuilt["marks_cleared"]] == [mark["mark_id"]]
    assert loom.source_marks(PAGE) == []
    assert loom.sources(PAGE)[A] == ("live", 2, 0)
