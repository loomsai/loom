"""A user erasure of corrections, run as real SQL on clickhouse-local: every version of a
correction that rests on the user in any version goes, and a correction the user only
decided keeps its rows and loses their name and their words. `decided_by` holds the
decider's person, not the `actor` of the token they used."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from server.core import lease_writes
from server.erasure.store import steps_ledgers as ledger_steps
from server.erasure.store.predicates import CORRECTION_PERSON
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NAMED = f"SELECT count() AS n FROM loom.corrections WHERE org = 'o' AND {CORRECTION_PERSON}"
WORDS = "Superseded by the pricing review."


def _versions(*rows: str) -> str:
    """Every version in one part, not folded on insert: the test reads each version."""
    return (
        "INSERT INTO loom.corrections (org, namespace, user_id, correction_id, version, attempt,"
        " opened_by, people, inputs, limits, max_idle_s, state, reason, decided_by,"
        " decision_reason, actor, opened_at) SETTINGS optimize_on_insert = 0 VALUES "
        + ", ".join(rows)
    )


def _version(
    correction_id: str,
    version: int,
    *,
    people: tuple[str, ...] = ("alice",),
    user_id: str = "-",
    state: str = "open",
    reason: str = "",
    decided_by: str = "",
    decision_reason: str = "",
    actor: str = "human:alice",
    org: str = "o",
    namespace: str = "ns",
) -> str:
    named = ", ".join(f"'{p}'" for p in people)
    return (
        f"('{org}', '{namespace}', '{user_id}', '{correction_id}', {version}, 1, 'human:alice',"
        f" [{named}],"
        f" '[]', '{{}}', 3600, '{state}', '{reason}', '{decided_by}', '{decision_reason}',"
        f" '{actor}', now64(3))"
    )


@pytest.fixture
def unfenced(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    taken: list[str] = []

    @asynccontextmanager
    async def fenced(name: str, **_: Any) -> AsyncIterator[Callable[[bool], None]]:
        taken.append(name)
        yield lambda _uncertain: None

    monkeypatch.setattr(lease_writes, "fenced", fenced)
    return taken


@pytest.mark.asyncio
async def test_a_user_erasure_deletes_the_rows_that_rest_on_the_user_and_clears_a_decider(
    tmp_path: Path, unfenced: list[str]
) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("corrections"),
        _versions(
            # Rests on erin: a report she filed is among its inputs. Both versions go.
            _version("c1", 1, people=("alice", "Erin")),
            _version("c1", 2, people=("alice", "Erin"), state="closed", reason="Done."),
            # Stored under erin's user id, whoever opened it.
            _version("c2", 1, user_id="ERIN"),
            # erin cancelled alice's correction through her service account.
            _version("c3", 1),
            _version(
                "c3",
                2,
                state="cancelled",
                reason=WORDS,
                decided_by="erin",
                decision_reason=WORDS,
                actor="process:sa:erin-bot",
            ),
            # erin rejected the plan of a closed one: its reason is alice's, the opener's.
            _version(
                "c4",
                1,
                state="closed",
                reason="No change needed.",
                decided_by="erin",
                decision_reason=WORDS,
                actor="human:erin",
            ),
            # Nothing of erin's.
            _version("c5", 1, state="cancelled", reason="Stopped.", decided_by="mark"),
            # Came to rest on erin at its second version, when a stage read her report:
            # the version before it names nothing of hers and goes with the rest.
            _version("c6", 1),
            _version("c6", 2, people=("alice", "erin")),
            _version("c6", 3, people=("alice", "erin"), state="closed", reason="Done."),
            # The same id in another namespace and in another org is another correction.
            _version("c6", 1, namespace="other"),
            _version("c6", 1, org="p"),
        ),
    )
    erin = {"spellings": ["erin"]}
    assert (await ch.query_one(NAMED, erin))["n"] == 7

    await ledger_steps.delete_corrections_by_user("o", ["erin"], ch=ch)

    assert unfenced == ["corrections.writer/o"]
    assert (await ch.query_one(NAMED, erin))["n"] == 0
    others = await ch.query_all(
        "SELECT org, namespace, version FROM loom.corrections WHERE correction_id = 'c6'"
        " ORDER BY org, namespace"
    )
    assert [(r["org"], r["namespace"], r["version"]) for r in others] == [
        ("o", "other", 1),
        ("p", "ns", 1),
    ]
    rows = await ch.query_all(
        "SELECT correction_id, version, state, reason, decided_by, decision_reason, actor"
        " FROM loom.corrections WHERE org = 'o' AND namespace = 'ns'"
        " ORDER BY correction_id, version"
    )
    assert [
        (
            r["correction_id"],
            r["version"],
            r["reason"],
            r["decided_by"],
            r["decision_reason"],
            r["actor"],
        )
        for r in rows
    ] == [
        ("c3", 1, "", "", "", "human:alice"),
        # The canceller's words, name and token are gone; the row stays its opener's.
        ("c3", 2, "", "", "", ""),
        # A closed row's reason is its opener's and stays.
        ("c4", 1, "No change needed.", "", "", ""),
        ("c5", 1, "Stopped.", "mark", "", "human:alice"),
    ]


@pytest.mark.asyncio
async def test_a_namespace_erasure_deletes_every_version_of_its_corrections(
    tmp_path: Path, unfenced: list[str]
) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("corrections"),
        _versions(_version("c1", 1), _version("c1", 2)),
        "INSERT INTO loom.corrections (org, namespace, correction_id, version, attempt,"
        " opened_by, inputs, limits, max_idle_s, state, opened_at) VALUES"
        " ('o', 'other', 'c9', 1, 1, 'human:alice', '[]', '{}', 3600, 'open', now64(3))",
    )
    await ledger_steps.delete_corrections_by_namespace("o", "ns", ch=ch)
    rows = await ch.query_all("SELECT namespace, correction_id FROM loom.corrections")
    assert [(r["namespace"], r["correction_id"]) for r in rows] == [("other", "c9")]
    assert unfenced == ["corrections.writer/o"]
