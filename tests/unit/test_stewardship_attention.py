"""`attention`, the derivation `stewardship.list` and the reminder share, over the
in-memory table of test_stewardship_assign: its counts are the list's, `nobody_to_act`
counts the items no account can act on, and a namespace past the read's cap says so
without failing."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.core.errors import LoomServerError
from server.memory.api.models_stewardship import StewardshipAssignInput, StewardshipListInput
from server.memory.app import stewardship as app
from tests.unit.test_stewardship_assign import ANA, BO, NS, ORG, _World
from tests.unit.test_stewardship_assign import world as world  # the table and the grants


async def _assign(key: str, **fields: Any) -> None:
    kind = fields.pop("target_kind", "memory")
    await app.handle_stewardship_assign(
        StewardshipAssignInput(org=ORG, namespace=NS, target_kind=kind, target_key=key, **fields)
    )


async def _three_items(world: _World) -> None:
    """One item of a steward who can act, one of a steward with no grant and one of a
    group: the last two have nobody to act while no fallback steward is named."""
    for key in ("b", "c"):
        world.holds(key)
    await _assign("glossary/sla", steward=ANA, review_every_days=90)
    await _assign("b", steward=BO, review_every_days=90)
    await _assign("c", steward="group:platform", review_every_days=90)
    del world.roles[BO]


async def test_the_list_and_attention_count_the_same(world: _World) -> None:
    """Fails when the list derives its counts apart from `attention`: a reminder would
    then count other items than the tab shows."""
    await _three_items(world)
    derived = await app.attention(ORG, NS, naive_utc_now())
    listed = await app.handle_stewardship_list(StewardshipListInput(org=ORG, namespace=NS))
    assert listed.counts.model_dump() == {
        "total": len(derived.items),
        "by_state": derived.by_state,
        "by_problem": derived.by_problem,
        "nobody_to_act": derived.nobody_to_act,
    }
    assert derived.by_state == {"never_reviewed": 3}
    assert derived.by_problem == {"steward_no_grant": 1}
    assert (listed.fallback_steward, listed.fallback_problem) == (
        derived.fallback,
        derived.fallback_problem,
    )
    assert not derived.too_large


async def test_nobody_to_act_counts_items_no_account_can_act_on(world: _World) -> None:
    """Fails when an item whose steward cannot act, or a group's item, is not counted,
    or when an item the fallback steward answers for still is."""
    await _three_items(world)
    derived = await app.attention(ORG, NS, naive_utc_now())
    assert derived.nobody_to_act == 2
    # Only an account that can act is asked to, with the items of its own that wait.
    assert derived.should_act == {ANA: 1}

    await _assign("", target_kind="namespace", steward=ANA)
    derived = await app.attention(ORG, NS, naive_utc_now())
    assert (derived.nobody_to_act, derived.fallback) == (0, ANA)
    assert derived.should_act == {ANA: 3}

    # A confirmed review of the live content leaves the item `current`: nobody is asked.
    for key in ("glossary/sla", "b", "c"):
        await world.insert_event(
            {
                "org": ORG,
                "namespace": NS,
                "target_kind": "memory",
                "target_key": key,
                "agent": "-",
                "event": "review",
                "at": datetime(2026, 3, 1),
                "result": "confirmed",
                "sha256": "a" * 64,
                "target_version": 7,
                "actor": f"human:{ANA}",
            }
        )
    derived = await app.attention(ORG, NS, datetime(2026, 3, 2))
    assert derived.by_state == {"current": 3}
    assert (derived.nobody_to_act, derived.should_act) == (0, {})


async def test_over_the_cap_attention_says_too_large_and_the_list_fails_as_before(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read that reached its cap is served as the whole namespace, or
    when `attention` raises where a pass must skip the namespace and go on."""
    await _three_items(world)
    monkeypatch.setattr(app, "_STATE_CAP", 3)
    derived = await app.attention(ORG, NS, naive_utc_now())
    assert derived == app.Attention(too_large=True)
    with pytest.raises(LoomServerError) as failed:
        await app.handle_stewardship_list(StewardshipListInput(org=ORG, namespace=NS))
    assert "holds more items under stewardship than one list reads" in str(failed.value)
