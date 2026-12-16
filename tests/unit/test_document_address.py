"""`sources.document_address` and `document_addresses_in`: a value a person pastes (a
Drive or Slack link, another form of an address) resolved to the one stored document
of the namespace it names, live or a tombstone in its restore window. The keyed head
read and the team-id read are faked; every call is recorded."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.knowledge.app import sources
from server.knowledge.store import documents as documents_repo

ORG, NS = "acme", "legal"
TEAM, CHANNEL, FILE = "T0123ABCD", "C0123ABCD", "1FiLeIdOfADocument_x"
EDIT = f"https://docs.google.com/document/d/{FILE}/edit"
PERMALINK = f"https://acme.slack.com/archives/{CHANNEL}/p1701234567123456"
THREAD = f"slack://{TEAM}/{CHANNEL}/1701234567.123456"
DAY = f"slack://{TEAM}/{CHANNEL}/day/2023-11-29"


class _Store:
    """Stored heads by address, `None` for a live one and the days since its delete for
    a tombstone; each head read and team read recorded."""

    def __init__(self, heads: dict[str, int | None], teams: tuple[str, ...] = (TEAM,)) -> None:
        self.heads = heads
        self.teams = teams
        self.head_reads: list[list[str]] = []
        self.team_reads = 0

    async def head_facts(self, org: str, namespace: str, uris: list[str], **_: Any) -> dict:
        assert (org, namespace) == (ORG, NS)
        self.head_reads.append(list(uris))
        now = naive_utc_now()
        return {
            u: {
                "version": 1,
                "superseded_at": None if (age := self.heads[u]) is None else now - timedelta(age),
            }
            for u in uris
            if u in self.heads
        }

    async def slack_team_ids(self, org: str, namespace: str) -> tuple[str, ...]:
        self.team_reads += 1
        return self.teams


@pytest.fixture()
def stored(monkeypatch: pytest.MonkeyPatch):
    def install(heads: dict[str, int | None], teams: tuple[str, ...] = (TEAM,)) -> _Store:
        store = _Store(heads, teams)
        monkeypatch.setattr(documents_repo, "head_facts", store.head_facts)
        monkeypatch.setattr(sources.store, "slack_team_ids", store.slack_team_ids)
        return store

    return install


async def test_a_sharing_link_resolves_to_the_stored_form(stored) -> None:
    store = stored({EDIT: None})
    view = f"https://docs.google.com/document/d/{FILE}/view?usp=sharing"
    assert await sources.document_address(ORG, NS, view) == EDIT
    assert await sources.document_address(ORG, NS, EDIT) == EDIT
    assert store.team_reads == 0  # no Slack link, no team read


async def test_a_permalink_names_its_thread_before_its_day(stored) -> None:
    """Fails when the channel-day wins over the thread the person pointed at, or when a
    channel-day alone is not found."""
    stored({THREAD: None, DAY: None})
    assert await sources.document_address(ORG, NS, PERMALINK) == THREAD
    store = stored({DAY: None})
    assert await sources.document_address(ORG, NS, PERMALINK) == DAY
    assert store.team_reads == 1


async def test_a_tombstone_resolves_only_inside_its_restore_window(stored) -> None:
    stored({EDIT: 10})
    assert await sources.document_address(ORG, NS, EDIT) == EDIT
    stored({EDIT: 90})
    assert await sources.document_address(ORG, NS, EDIT) is None


async def test_a_value_naming_nothing_resolves_to_none(stored) -> None:
    stored({})
    assert await sources.document_address(ORG, NS, PERMALINK) is None


async def test_several_values_share_one_head_read_and_one_team_read(stored) -> None:
    """Fails when each value reads heads or teams on its own: one read over the union of
    every value's candidates, answers keyed by each value as given."""
    store = stored({EDIT: None, THREAD: None})
    drive = f"https://drive.google.com/file/d/{FILE}/view"
    values = [f" {EDIT}?usp=sharing", PERMALINK, drive]
    found = await sources.document_addresses_in(ORG, NS, values)
    assert found == {values[0]: EDIT, PERMALINK: THREAD, drive: None}
    assert store.team_reads == 1
    [read] = store.head_reads
    assert {EDIT, THREAD, DAY, drive, f"https://drive.google.com/file/d/{FILE}/edit"} <= set(read)


async def test_a_long_list_slices_the_head_read_and_reads_teams_once(stored) -> None:
    store = stored({})
    values = [f"{PERMALINK}?n={n:04d}&utm={'x' * 150}" for n in range(500)]
    found = await sources.document_addresses_in(ORG, NS, values)
    assert set(found) == set(values) and not any(found.values())
    assert store.team_reads == 1
    assert len(store.head_reads) > 1  # one parameter carries at most 64 KiB
    # each value, the permalink without its query, and its thread and day
    assert len({u for read in store.head_reads for u in read}) == 500 + 3
