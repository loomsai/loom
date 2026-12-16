"""Ending a session in its family key (`ClickHouseStore.end_family`), what each
form of an ended key answers, how long an ended session's revocation row lasts,
and how a subject's revocation counts the sessions it ends."""

from __future__ import annotations

import time
from typing import Any

import pytest

from server.auth import claims, oauth, revocation, subject_revocation
from server.auth.oauth_store import (
    CodeReplayed,
    FamilyEnd,
    Grant,
    SessionEnded,
    SessionRetired,
    token_id,
)
from server.settings.catalog import AuthSettings
from tests.unit.oauth_store_fake import MemoryOAuthStore

_KEY = "family:f"


class _Store(MemoryOAuthStore):
    """Records the expiry each change of a key is written with."""

    def __init__(self) -> None:
        super().__init__()
        self.expiry: dict[str, int] = {}

    async def _swap(self, key: str, old: str | None, new: str, expires_at: int) -> str | None:
        held = await super()._swap(key, old, new, expires_at)
        if held == new:
            self.expiry[key] = expires_at
        return held


def _grant(generation: int, exp: int | None = None) -> Grant:
    return {
        "client_id": "loom-cli",
        "redirect_uri": "",
        "code_challenge": "",
        "subject": "alice",
        "org": "acme",
        "namespaces": ["alice"],
        "roles": ["writer"],
        "exp": exp or int(time.time()) + 3600,
        "family": "f",
        "generation": generation,
        "upstream_refresh": "",
    }


@pytest.mark.parametrize(
    ("loaded", "current"), [("3:rid", "rid"), ("3:spending:1700000000:abc", None)]
)
async def test_ending_moves_the_key_one_generation_past_what_it_holds(
    loaded: str, current: str | None
) -> None:
    store = _Store()
    store.keeper[_KEY] = loaded
    end = await store.end_family("f", 1_900_000_000, 1_800_000_120)
    assert end.by_this_call and end.current_token_id == current
    generation, ended, at, nonce = store.keeper[_KEY].split(":")
    assert (generation, ended, int(at)) == ("4", "ended", end.at) and nonce
    assert store.expiry[_KEY] == 1_900_000_000
    # Stopping on it: found ended, not ended again.
    assert await store.end_family("f", 1_900_000_000, 1_800_000_120) == FamilyEnd(
        end.at, by_this_call=False
    )


async def test_a_retired_key_ends_at_its_own_generation() -> None:
    store = _Store()
    store.keeper[_KEY] = "4:ended"  # retire_refresh's, from a refused refresh of generation 3
    assert (await store.end_family("f", 1_900_000_000, 1_800_000_120)).by_this_call
    assert store.keeper[_KEY].startswith("4:ended:")


async def test_an_absent_key_is_created_ended() -> None:
    store = _Store()
    end = await store.end_family("f", 1_900_000_000, create_until=1_800_000_120)
    assert end.by_this_call and store.keeper[_KEY].startswith("1:ended:")
    assert store.expiry[_KEY] == 1_800_000_120


async def test_a_read_behind_keeper_finds_the_key_through_the_insert() -> None:
    store = _Store()
    store.keeper[_KEY] = "2:rid"
    store.lag_once()
    end = await store.end_family("f", 1_900_000_000, create_until=1_800_000_120)
    assert end.by_this_call and store.keeper[_KEY].startswith("3:ended:")
    assert store.expiry[_KEY] == 1_900_000_000


async def test_of_two_enders_the_first_value_stands_and_the_other_finds_it() -> None:
    store = _Store()
    store.keeper[_KEY] = "2:rid"
    first = await store.end_family("f", 1_900_000_000, 1_800_000_120)
    held = store.keeper[_KEY]
    loads = iter(["2:rid"])  # the second ender read the key before the first wrote it

    async def stale_then_real(key: str) -> str | None:
        return next(loads, None) or store.keeper.get(key)

    store._get = stale_then_real  # type: ignore[method-assign]
    second = await store.end_family("f", 1_900_000_000, 1_800_000_120)
    assert first.by_this_call
    assert second == FamilyEnd(first.at, by_this_call=False)
    assert store.keeper[_KEY] == held


async def test_a_key_that_keeps_changing_is_busy() -> None:
    store = _Store()
    count = iter(range(100))

    async def moving(key: str) -> str:
        return f"{next(count)}:rid"

    store._get = moving  # type: ignore[method-assign]
    with pytest.raises(claims.Busy):
        await store.end_family("f", 1_900_000_000, 1_800_000_120)


async def test_each_ended_form_answers_the_token_that_meets_it() -> None:
    store = _Store()
    grant = _grant(3)
    store.refresh[token_id("t")] = grant
    store.keeper[_KEY] = "4:ended"  # a refused refresh: retired, no session ended
    with pytest.raises(SessionRetired) as retired:
        await store.take_refresh("t", "loom-cli")
    assert not isinstance(retired.value, SessionEnded)
    store.keeper[_KEY] = "4:ended:1700000000:abc"
    with pytest.raises(SessionEnded) as ended:
        await store.take_refresh("t", "loom-cli")
    assert ended.value.ended_at == 1_700_000_000
    store.keeper[_KEY] = "5:ended:1700000000:abc"  # ended after a later token was issued
    with pytest.raises(CodeReplayed):
        await store.take_refresh("t", "loom-cli")


async def test_a_save_that_meets_an_ended_key_refuses_for_good() -> None:
    store = _Store()
    store.keeper[_KEY] = "1:ended:1700000000:abc"  # a replayed code ended it first
    with pytest.raises(SessionEnded):
        await store.save_refresh("t", _grant(0))
    store.keeper[_KEY] = "0:other"
    with pytest.raises(claims.Changed) as changed:
        await store.save_refresh("t", _grant(0))
    assert not isinstance(changed.value, SessionEnded)


async def test_only_an_ended_key_reads_as_ended() -> None:
    store = _Store()
    store.keeper["family:live"] = "2:rid"
    store.keeper["family:refused"] = "3:ended"
    store.keeper["family:ended"] = "3:ended:1700000000:a"
    families = ["live", "refused", "ended", "absent"]
    assert await store.ended_families(families) == {"ended"}


@pytest.mark.parametrize(
    ("generation", "value", "current"),
    [
        (2, "2:rid", True),
        (2, "2:spending:1700000000:a", True),  # a put-back can still restore it
        (2, "3:other", False),
        (2, "3:ended", False),  # a refusal retired it
        (2, "3:ended:1700000000:a", False),
        # Saved by a refresh whose session ended before it swapped the key in.
        (3, "3:ended:1700000000:a", False),
    ],
)
async def test_the_provisioning_census_reads_each_form_of_a_session_key(
    monkeypatch: pytest.MonkeyPatch, generation: int, value: str, current: bool
) -> None:
    from server.cli import cell_scim

    async def get(client: Any, key: str) -> str:
        assert key == _KEY
        return value

    monkeypatch.setattr(claims, "get", get)
    identity = ("", "rid", "acme", "alice", "", "f", generation, 0)
    assert await cell_scim._current_session(None, identity, time.monotonic() + 30) is current


def test_an_ended_sessions_row_follows_the_setting_caps_not_the_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import annotated_types

    from server.auth import device
    from server.settings import Settings

    assert device._DEVICE_TTL >= oauth._CODE_TTL  # a put-back code expires sooner
    row = oauth._session_row_s()
    # A deployment's own values, changed during a roll, do not shorten it.
    monkeypatch.setattr(oauth.settings, "oauth_access_token_ttl_seconds", 60)
    monkeypatch.setattr(oauth.settings, "jwt_leeway_seconds", 0)
    assert oauth._session_row_s() == row
    # A raised cap lengthens it by as much.
    leeway = Settings.model_fields["jwt_leeway_seconds"]
    cap = oauth._setting_cap("jwt_leeway_seconds")
    monkeypatch.setattr(leeway, "metadata", [annotated_types.Le(cap + 100)])
    assert oauth._session_row_s() == row + 100


def test_a_row_written_for_a_session_found_ended_lasts_from_its_end() -> None:
    ended_at = int(time.time()) - 86000
    until = oauth._row_until(FamilyEnd(ended_at, by_this_call=False))
    assert until.timestamp() == ended_at + oauth._session_row_s()


def test_a_first_issue_has_room_past_its_longest_provisioning_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import scim_people

    # The longest decision: ch_timeout_read_s at or past SCIM_DECISION_S. That the
    # deadline still ends inside the SDK's wait is
    # test_a_refresh_ends_well_before_a_spend_counts_as_abandoned.
    monkeypatch.setattr(scim_people.settings, "ch_timeout_read_s", 3600.0)
    decision = scim_people._decision_seconds()
    assert decision + oauth._ISSUE_READS_S <= oauth._REFRESH_DEADLINE_S


def test_a_leeway_past_its_cap_is_refused() -> None:
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        AuthSettings(jwt_leeway_seconds=301)


async def _finish(monkeypatch: pytest.MonkeyPatch, store: MemoryOAuthStore) -> int:
    """How many sessions an outright revocation of alice counts as ended by it."""
    from server.auth import account_lifecycle, oauth_store, service_accounts

    async def cutoffs(subjects: list[str], **kw: Any) -> dict[str, int | None]:
        return {"alice": None}

    async def nothing(*a: Any, **kw: Any) -> set[str]:
        return set()

    async def families(subject: str) -> dict[str, int]:
        return {"logged-out": 0, "refused": 0, "live": 0, "revoked": 0}

    monkeypatch.setattr(revocation, "cutoffs", cutoffs)
    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset({"revoked"}))
    monkeypatch.setattr(account_lifecycle, "stop_connections", nothing)
    monkeypatch.setattr(oauth_store, "session_families", families)
    monkeypatch.setattr(service_accounts, "revoke_created_by", nothing)
    monkeypatch.setattr(subject_revocation, "audit_revocation", nothing)
    monkeypatch.setattr(oauth, "store", store)
    row = {"jti": "alice", "issued_before": None}
    return (await subject_revocation.finish("alice", row, False, by="ops", org="acme")).sessions


async def test_a_revocation_counts_only_the_sessions_it_ends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryOAuthStore()
    store.keeper["family:logged-out"] = "2:ended:1700000000:a"  # its row lapsed days ago
    store.keeper["family:refused"] = "2:ended"  # a refused refresh: no session ended
    store.keeper["family:live"] = "1:rid"
    assert await _finish(monkeypatch, store) == 2  # refused and live


async def test_a_revocation_reads_every_sessions_key_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryOAuthStore()
    reads: list[list[str]] = []
    read = store._get_many

    async def recorded(keys: list[str]) -> dict[str, str]:
        reads.append(keys)
        return await read(keys)

    store._get_many = recorded  # type: ignore[method-assign]
    await _finish(monkeypatch, store)
    assert reads == [["family:logged-out", "family:refused", "family:live"]]


async def test_an_unreadable_key_counts_by_the_row_and_the_revocation_completes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = MemoryOAuthStore()

    async def busy(keys: list[str]) -> dict[str, str]:
        raise claims.Busy("keys")

    store._get_many = busy  # type: ignore[method-assign]
    assert await _finish(monkeypatch, store) == 3  # every family without a row


def _older_build_answer(now: str, generation: int) -> str:
    """What N-1's `ClickHouseStore.take_refresh` answers a token of `generation`
    whose spend found `now` in its key: its comparisons, copied from the build
    before sessions ended in their key. Past them it takes over an abandoned
    spend or is busy, which an ended value of a later generation never reaches."""
    if now == f"{generation + 1}:ended":
        return "SessionRetired"
    if int(now.split(":", 1)[0]) > generation:
        return "CodeReplayed"
    return "taken over or Busy"


async def test_an_older_build_reads_an_ended_key_as_a_replay() -> None:
    store = _Store()
    store.keeper[_KEY] = "3:rid"
    await store.end_family("f", 1_900_000_000, 1_800_000_120)
    ended = store.keeper[_KEY]
    assert _older_build_answer(ended, 3) == "CodeReplayed"  # the current token
    assert _older_build_answer(ended, 2) == "CodeReplayed"  # an older one
    assert _older_build_answer("4:ended", 3) == "SessionRetired"  # a refusal, as before
