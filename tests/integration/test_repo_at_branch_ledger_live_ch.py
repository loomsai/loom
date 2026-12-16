"""A code call that names a branch as `<repository>@<branch>` is ledgered under the
namespace it ran on, on live ClickHouse: an erasure export of that namespace finds the rows
both transports wrote, and one of the name as written finds none.

Skips cleanly when LOOM_CH_HOST is unset.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import Iterator
from typing import Any

import pytest

from tests.unit.test_repo_at_branch import ORG, _registry, ledgered_rows, probe

__all__ = ["_registry", "probe"]  # the unit file's fixtures, used here

pytestmark = pytest.mark.skipif(
    not os.environ.get("LOOM_CH_HOST"),
    reason="LOOM_CH_HOST not set — integration tests require a live CH",
)


@pytest.fixture(autouse=True)
def _no_org_suspended(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """The probe turns sign-in on, so each call first reads the deployment's own org
    directory (`org_registry.local_states`), which this process's unconnected client cannot
    read: the directory suspends no org, as in the unit suite. The copy is process state, so
    it starts unread and is left unread for the next test."""
    from server.core import org_registry

    async def _none_suspended() -> dict[str, str]:
        return {}

    org_registry._local._reset_for_tests(None, read_age_s=None, due_in_s=0)
    monkeypatch.setattr(org_registry._local, "_read", _none_suspended)
    yield
    org_registry._local._reset_for_tests(None, read_age_s=None, due_in_s=0)


def test_an_erasure_of_the_resolved_namespace_finds_the_rows_of_a_branch_named_call(
    probe: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.ch import get_client
    from server.erasure.store.exports import export_agent_events

    rows = ledgered_rows(probe, monkeypatch, "Acme/kj@26.7")
    ids = {e.request_id for e in rows}
    assert len(ids) == 2

    async def run() -> tuple[set[str], set[str]]:
        ch = get_client()
        await ch.connect()
        try:
            # As the event writer flushes them.
            await ch.insert(
                "loom.agent_events", [e.to_row() for e in rows], settings={"async_insert": 0}
            )
            found = await export_agent_events(ORG, "namespace", "code-kj-26-7", limit=10**6, ch=ch)
            named = await export_agent_events(ORG, "namespace", "Acme/kj@26.7", limit=10**6, ch=ch)
        finally:
            await ch.disconnect()
        return {r["request_id"] for r in found}, {r["request_id"] for r in named}

    found, named = asyncio.run(run())
    assert ids <= found
    assert not ids & named
