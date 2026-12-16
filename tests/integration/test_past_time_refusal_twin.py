"""The refusal probe of a read of the past against the digest match of one scope.

A read of the past probes the refusal scopes of all its users in two statements
(`ledger_and_sizes`, `refused_sized`). The write fence's own match, one scope at a time
(`refused_values`), is the reference: for every user and scope the two must agree, or a
read serves a text its writer deleted, or withholds one nobody did.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "refusal-twin"
# Longer than one anchor hashes, so its deletion is found through its anchor.
_LONG = "the vault behind the third door opens with the phrase tangerine harbour at dusk"
_SHORT = "gate code blue seven"
_NAMESPACE_WIDE = (
    "every laptop of the finance team is wiped on the first monday of the quarter at noon"
)
_EVERYWHERE = "carol left the company"
_RECORD = {"pin": 4411, "door": "east"}


@pytest.fixture
async def store_client() -> AsyncIterator[Any]:
    from server.core.ch import CHClient

    client = CHClient()
    await client.connect()
    yield client
    await client.disconnect()


async def _delete(ch: Any, org: str, user: str, value: Any, **scope: Any) -> None:
    from server.memory.store import refusals

    row = refusals.content_policy_row({"org": org, "namespace": NS, "user_id": user}, value)
    await refusals.record_clickhouse(ch, [row], **scope)


async def test_the_probe_of_many_users_agrees_with_each_users_own(
    store_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Deletions of each kind (a short text, a long passage, a whole record) lie in the
    scopes of four users: a point deletion, an erasure's, the namespace's own and a
    deletion of a user everywhere. Each user's texts, some holding a deleted passage
    inside a longer one, are probed in both scopes. Fails when the probe of all the
    users answers any of them other than that user's own digest match does."""
    from server.memory.store import past_time as store
    from server.memory.store import refusals

    monkeypatch.setattr(refusals, "_writer", lambda: "process:test")
    org = unique_org("refusal-twin")
    ch = store_client
    await _delete(ch, org, "alice", _SHORT)
    await _delete(ch, org, "alice", _LONG)
    await _delete(ch, org, "bob", _RECORD, scope_kind="erased_identity")
    await _delete(ch, org, "bob", _LONG, scope_kind="erased_identity")
    await _delete(ch, org, "-", _NAMESPACE_WIDE, scope_kind="namespace")
    await _delete(ch, org, "carol", _EVERYWHERE, scope_kind="user_id", scope_value="carol")
    texts: list[Any] = [
        _SHORT,
        f"remember that the {_SHORT} until friday",
        f"a note: {_LONG}, and nothing else",
        _RECORD,
        {"note": "a record that holds another", "inner": _RECORD},
        f"the policy says {_NAMESPACE_WIDE} without exception",
        f"hr wrote that {_EVERYWHERE} last week",
        "a text nobody deleted, of about the same length as the others here",
        "short",
    ]
    reads = [
        (user, erasure_only, [value])
        for user in ("alice", "bob", "carol", "dave")
        for erasure_only in (False, True)
        for value in texts
    ]
    # And a probe of several texts at once, as a page of one user's keys is: every text
    # under alice, and under dave every text but the one the namespace's scope refuses.
    reads += [("alice", False, texts), ("dave", False, texts[:5] + texts[6:])]
    probes = [
        refusals.read_probe((org, NS, user), values, erasure_only=erasure_only)
        for user, erasure_only, values in reads
    ]
    erasures, sizes = await store.ledger_and_sizes(org, NS, int(time.time()), 60, probes, ch=ch)
    assert erasures == []
    grouped = await refusals.refused_sized(ch, list(zip(probes, sizes, strict=True)))
    own = [
        await refusals.refused_values(ch, (org, NS, user), values, erasure_only=erasure_only)
        for user, erasure_only, values in reads
    ]
    differ = [
        (read, ours, theirs)
        for read, ours, theirs in zip(reads, grouped, own, strict=True)
        if ours != theirs
    ]
    assert not differ, differ
    refused = {
        (user, erasure_only, texts.index(values[0]))
        for (user, erasure_only, values), hit in zip(reads, own, strict=True)
        if hit and len(values) == 1
    }
    # The cases the comparison must hold: a point deletion is the user's alone and no
    # erasure's, a passage is found inside a longer text, an erasure's refusal holds in
    # both scopes, and the namespace's own and a user's everywhere reach as they should.
    assert {("alice", False, 0), ("alice", False, 1), ("alice", False, 2)} <= refused
    assert not {("alice", True, n) for n in (0, 1, 2)} & refused
    assert {("bob", only, n) for only in (False, True) for n in (2, 3, 4)} <= refused
    assert {(user, True, 5) for user in ("alice", "bob", "carol", "dave")} <= refused
    assert {("carol", False, 6), ("carol", True, 6)} <= refused
    assert {n for user, _, n in refused if user == "dave"} == {5}
    assert grouped[-2:] == [True, False]
