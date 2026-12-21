"""A user erasure blanks the user as the admin who added people to a namespace's
attribution opt-out list (`namespaces.forget_optout_adder`): under each such namespace's
directory claim, under every spelling the directory ties to the user, the whole row carried
and every entry kept, a person's opt-out outliving the admin who recorded it."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.erasure.app import saga_steps
from server.erasure.store import mutations
from server.knowledge.domain.attribution_optout import decode, encode, entry_of

ORG = "acme"
AT = datetime(2026, 11, 3, tzinfo=UTC)
UPDATED = datetime(2026, 11, 4, 9, 0, 0)


def _listed(*adders: str) -> str:
    return encode(
        [entry_of(ORG, f"p{i}@example.com", actor=a, at=AT) for i, a in enumerate(adders)]
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    w: dict[str, Any] = {
        "lists": {
            "eng": _listed("human:Bob@acme.com", "human:alice@acme.com"),
            "ops": _listed("human:alice@acme.com"),
        },
        "claims": [],
        "writes": [],
        "kept": [],
    }

    async def spellings(org: str, user_id: str) -> list[str]:
        return ["bob", "bob@acme.com"]

    async def lists(org: str) -> dict[str, str]:
        return dict(w["lists"])

    async def row(org: str, namespace: str) -> dict[str, Any]:
        assert w["claims"][-1] == namespace, "read under the namespace's claim"
        return {
            "namespace": namespace,
            "title": "kept",
            "updated_at": UPDATED,
            "attribution_opt_out": w["lists"][namespace],
        }

    @asynccontextmanager
    async def claim(org: str, namespace: str) -> Any:
        w["claims"].append(namespace)
        yield

    async def write(
        org: str, rows: list[dict[str, Any]], *, edit: Any, keep_date: bool = False
    ) -> list[dict[str, Any]]:
        w["writes"].append((rows, edit))
        w["kept"].append(keep_date)
        return rows

    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    monkeypatch.setattr(saga_steps.principal_steps, "opt_out_lists", lists)
    monkeypatch.setattr(saga_steps.principal_steps, "namespace_row", row)
    monkeypatch.setattr(saga_steps, "account_change", claim)
    monkeypatch.setattr(saga_steps.namespace_rows, "write", write)
    return w


async def test_the_users_entries_lose_their_adder_and_stay(world: dict[str, Any]) -> None:
    assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 1

    assert world["claims"] == ["eng"]  # a list the user added no one to is not touched
    [([row], edit)] = world["writes"]
    assert row["title"] == "kept" and row["updated_at"] > UPDATED
    entries = decode(row["attribution_opt_out"])
    assert [e.added_by for e in entries] == ["", "human:alice@acme.com"]
    assert [e.sha256 for e in entries] == [e.sha256 for e in decode(world["lists"]["eng"])], (
        "every person stays on the list"
    )
    # Under Postgres the edit rewrites the locked head the same way.
    held = {"namespace": "eng", "attribution_opt_out": world["lists"]["eng"]}
    assert edit(held)["attribution_opt_out"] == row["attribution_opt_out"]
    assert edit(None) is None


async def test_the_rewrite_keeps_the_date_of_the_rows_last_writer(world: dict[str, Any]) -> None:
    """Fails when the step's rewrite is sent as a writer's, which the Postgres head dates
    by the clock: the check after a Postgres failover reads a registry row's date as its
    last write by a writer."""
    await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")

    assert world["kept"] == [True]


async def test_a_replay_leaves_an_entry_added_after_the_erasure_completed(
    world: dict[str, Any],
) -> None:
    """A replay names the second its erasure completed in. An entry the user added in a
    later second is a new write and keeps its adder; one added in that second or before
    loses it. A saga names no completion and blanks every entry the user added."""
    completed = datetime(2026, 11, 5, 12, 0, 0, tzinfo=UTC)
    bob = "human:bob@acme.com"
    times = (AT, completed + timedelta(milliseconds=999), completed + timedelta(seconds=1))
    world["lists"] = {
        "eng": encode(
            [entry_of(ORG, f"p{i}@example.com", actor=bob, at=at) for i, at in enumerate(times)]
        )
    }

    with mutations.completed_scope(completed):
        assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 2
    [([row], edit)] = world["writes"]
    assert [e.added_by for e in decode(row["attribution_opt_out"])] == ["", "", bob]
    # Under Postgres the edit rewrites the locked head under the same bound.
    held = {"namespace": "eng", "attribution_opt_out": world["lists"]["eng"]}
    assert edit(held)["attribution_opt_out"] == row["attribution_opt_out"]

    world["lists"]["eng"] = row["attribution_opt_out"]
    with mutations.completed_scope(completed):
        assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 0
    assert len(world["writes"]) == 1  # a replay run again leaves the later entry again
    assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 1


async def test_a_second_run_finds_nothing(world: dict[str, Any]) -> None:
    await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")
    [([row], _)] = world["writes"]
    world["lists"]["eng"] = row["attribution_opt_out"]

    assert await saga_steps._step_forget_optout_adder_by_user(ORG, "bob") == 0
    assert len(world["writes"]) == 1


async def test_a_list_this_build_does_not_read_stops_no_other(world: dict[str, Any]) -> None:
    world["lists"] = {"aaa": '[{"v": 2}]', **world["lists"]}

    with pytest.raises(ValueError, match="1 attribution opt-out lists did not read"):
        await saga_steps._step_forget_optout_adder_by_user(ORG, "bob")

    [([row], _)] = world["writes"]
    assert row["namespace"] == "eng", "the list it reads is blanked before the step fails"


def test_the_step_runs_after_the_collection_owner_step() -> None:
    names = [name for name, _ in saga_steps.USER_STEPS]
    assert names.index("namespaces.forget_optout_adder") > names.index("collections.forget_owner")
