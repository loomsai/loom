"""An org's limits: the defaults and an org's own override, the code repositories limit in
both modes, and the early refusals, which read the org's count under the Postgres authority
(its commits check, test_org_usage_counts.py) and refuse nothing and read nothing on a
ClickHouse-only deployment."""

from __future__ import annotations

import pytest

from server.core import org_quota, pg
from server.core import runtime_overrides as ro
from server.settings import settings


@pytest.fixture(autouse=True)
def fresh(monkeypatch: pytest.MonkeyPatch) -> None:
    org_quota.reset()
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(settings, "org_default_max_memories", 0)
    monkeypatch.setattr(settings, "org_default_max_documents", 0)
    yield
    org_quota.reset()


def test_an_own_limit_replaces_the_default_until_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "org_default_max_documents", 1)
    assert org_quota.limit("o", org_quota.DOCUMENTS) == 1
    assert org_quota.limit("o", org_quota.MEMORIES) == 0
    org_quota.set_limit("o", org_quota.DOCUMENTS, 3)
    assert org_quota.limit("o", org_quota.DOCUMENTS) == 3
    assert org_quota.limit("p", org_quota.DOCUMENTS) == 1
    org_quota.clear_limit("o", org_quota.DOCUMENTS)
    assert org_quota.limit("o", org_quota.DOCUMENTS) == 1


def test_code_repos_limit_falls_back_to_the_self_service_cap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_self_service_max_repos", 4)
    assert org_quota.limit("o", org_quota.CODE_REPOS) == 4
    org_quota.set_limit("o", org_quota.CODE_REPOS, 9)
    assert org_quota.limit("o", org_quota.CODE_REPOS) == 9


def test_adopt_takes_usable_rows_and_skips_the_rest(caplog: pytest.LogCaptureFixture) -> None:
    snapshot: ro.Snapshot = {
        ro.TENANT_QUOTA: {
            ("o", "memories"): {"limit": 5},
            ("o", "documents"): {"limit": 0},
            ("o", "bytes"): {"limit": 5},
            ("p", "memories"): {"limit": "5"},
            ("q",): {"limit": 5},
        }
    }
    org_quota.adopt(snapshot)
    org_quota.adopt(snapshot)
    assert org_quota.own_limit("o", "memories") == 5
    assert org_quota.own_limit("o", "documents") is None
    assert org_quota.own_limit("p", "memories") is None
    assert len([r for r in caplog.records if "not usable" in r.message]) == 4
    org_quota.adopt({})
    assert org_quota.own_limit("o", "memories") is None


@pytest.mark.asyncio
async def test_the_stored_limits_are_read_apart_from_this_processs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A set another process stored is read before this one adopts it, usable rows only."""

    async def load() -> ro.Snapshot:
        return {ro.TENANT_QUOTA: {("o", "documents"): {"limit": 5}, ("o", "bytes"): {"limit": 5}}}

    monkeypatch.setattr(ro, "load", load)
    org_quota.set_limit("o", org_quota.DOCUMENTS, 9)
    assert await org_quota.stored_limits() == {("o", "documents"): 5}
    assert org_quota.own_limit("o", org_quota.DOCUMENTS) == 9


@pytest.mark.asyncio
async def test_clickhouse_only_refuses_nothing_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With limits set and the org hinted at its limit, every early check admits, with no
    count read."""

    async def unread(*args: object) -> None:
        raise AssertionError("a count was read")

    monkeypatch.setattr(settings, "org_default_max_memories", 1)
    monkeypatch.setattr(org_quota, "counted_usage", unread)
    org_quota.set_limit("o", org_quota.DOCUMENTS, 1)
    org_quota.hold("o", org_quota.MEMORIES)
    org_quota.hold("o", org_quota.DOCUMENTS)
    for unit in org_quota.COUNTED_UNITS:
        await org_quota.refuse("o", unit, 1_000)
        await org_quota.refuse("o", unit, 1_000, read=True)
        assert await org_quota.room("o", unit, read=True) is None


@pytest.mark.asyncio
async def test_a_cli_process_reads_the_limits_before_it_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """In both modes: the code repositories limit holds on a ClickHouse-only deployment."""

    async def load() -> ro.Snapshot:
        return {ro.TENANT_QUOTA: {("o", "code_repos"): {"limit": 5}}}

    monkeypatch.setattr(ro, "load", load)
    await org_quota.load_once()
    assert org_quota.limit("o", org_quota.CODE_REPOS) == 5


def test_a_write_marks_the_heads_it_retires_only_inside_its_block() -> None:
    assert org_quota.retiring_heads() == 0
    with org_quota.retiring(3):
        assert org_quota.retiring_heads() == 3
    assert org_quota.retiring_heads() == 0
