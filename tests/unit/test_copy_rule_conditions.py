"""A copy rule's conditions select the same rows in ClickHouse and in Python.

The statement the server issues (`server.memory.store.copy_rules.candidates`) runs on
clickhouse-local over one fixture table; `server.memory.domain.copy_rules.matches` judges
the same rows as the statement's projection reads them. Each test names the keys a
condition selects, so it fails when the SQL fragment and `matches` disagree on a row and
when both agree on a wrong one.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.domain.copy_rules import (
    MAX_SERVED_DAYS,
    MAX_SERVED_READERS,
    CopyRuleConditions,
    canonical,
    matches,
    served_to_enough,
    stored_conditions,
)
from server.memory.store import copy_rules as store
from server.memory.store import receipt_reads
from server.memory.store.rows import MemoryRow, _hydrate
from server.memory.store.sql import _MEMORY_FINAL_PROJECTION
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

ORG, SOURCE = "acme", "alice-notes"
NOW = datetime(2030, 1, 31, 12, 0, 0)
H1, H2 = "a" * 64, "b" * 64
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "tags, pinned, actor, content_sha256, verified_by, verified_sha256, created_at, "
    "updated_at, tombstoned_at"
)


def _row(key: str, **over: Any) -> str:
    """One `VALUES` tuple: a semantic row `human:alice` wrote a day ago, namespace-wide
    under the agent `writer`, with no tag, pin or attestation."""
    f: dict[str, Any] = {
        "agent": "writer",
        "user_id": "-",
        "session_id": "-",
        "memory_type": "semantic",
        "tags": [],
        "pinned": 0,
        "actor": "human:alice",
        "verified_by": "",
        "verified_sha256": "",
        "updated_at": NOW - timedelta(days=1),
        "tombstoned_at": None,
        **over,
    }
    deleted = "NULL" if f["tombstoned_at"] is None else f"'{f['tombstoned_at']}'"
    return (
        f"('{ORG}', '{SOURCE}', '{f['agent']}', '{f['user_id']}', '{f['session_id']}', "
        f"'{key}', '{f['memory_type']}', '\"text of {key}\"', 1, {f['tags']!r}, "
        f"{f['pinned']}, '{f['actor']}', '{H1}', '{f['verified_by']}', "
        f"'{f['verified_sha256']}', '2029-06-01 00:00:00', '{f['updated_at']}', {deleted})"
    )


_BOB = {"verified_by": "human:bob", "verified_sha256": H1}
_ROWS = (
    # Meets every condition a rule can state.
    _row("runbook/deploy", tags=["runbook", "approved"], pinned=1, **_BOB),
    _row("runbook/rollback", memory_type="procedural", tags=["runbook"], agent="planner"),
    _row("note/standup", tags=["oncall"]),
    # The three attestations that are not another person's of the current content.
    _row("note/self-verified", verified_by="human:alice", verified_sha256=H1),
    _row("note/ci-verified", verified_by="process:ci", verified_sha256=H1),
    _row("note/stale-verified", verified_by="human:bob", verified_sha256=H2),
    # The same row as runbook/deploy, filed under a user, and one filed under a session.
    _row("runbook/of-a-user", tags=["runbook", "approved"], pinned=1, user_id="u1", **_BOB),
    _row("runbook/of-a-session", tags=["runbook"], session_id="s1"),
    _row("runbook/deleted", tags=["runbook"], tombstoned_at=NOW - timedelta(hours=1)),
    # Updated exactly 30 days before NOW, and one second earlier.
    _row("age/at-the-bound", updated_at=NOW - timedelta(days=30)),
    _row("age/past-the-bound", updated_at=NOW - timedelta(days=30, seconds=1)),
)
_SETUP = (
    ddl("memory"),
    f"INSERT INTO loom.memory ({_COLUMNS}) VALUES " + ", ".join(_ROWS),
)


def _stored() -> list[MemoryRow]:
    """Every fixture row as the candidate statement's projection reads it."""
    rows = run(
        list(_SETUP),
        _MEMORY_FINAL_PROJECTION + " WHERE org = {org:String} AND namespace = {ns:String}",
        {"org": ORG, "ns": SOURCE},
    )
    assert len(rows) == len(_ROWS)
    return [_hydrate(r) for r in rows]


async def _selected(conditions: dict[str, Any]) -> list[str]:
    """The keys the statement selects, in its order, after checking that `matches` picks
    the same rows from the whole table."""
    parsed = CopyRuleConditions.model_validate(conditions)
    by_sql = [
        r.memory_key
        for r in await store.candidates(
            ORG, SOURCE, parsed, now=NOW, scope=WHOLE_NAMESPACE, limit=100, ch=LocalCH(*_SETUP)
        )
    ]
    by_python = {
        r.memory_key
        for r in _stored()
        if r.user_id == "-" and r.tombstoned_at is None and matches(parsed, r, NOW)
    }
    assert set(by_sql) == by_python, conditions
    return by_sql


async def test_memory_type_selects_rows_of_that_type() -> None:
    assert await _selected({"memory_type": "procedural"}) == ["runbook/rollback"]


async def test_key_prefix_selects_keys_that_start_with_it() -> None:
    assert await _selected({"key_prefix": "note/s"}) == [
        "note/self-verified",
        "note/stale-verified",
        "note/standup",
    ]


async def test_tags_all_needs_every_tag() -> None:
    assert await _selected({"tags_all": ["approved", "runbook"]}) == ["runbook/deploy"]


async def test_tags_any_needs_one_tag() -> None:
    assert await _selected({"tags_any": ["approved", "oncall"]}) == [
        "note/standup",
        "runbook/deploy",
    ]


async def test_pinned_selects_pinned_rows() -> None:
    assert await _selected({"pinned": True}) == ["runbook/deploy"]


async def test_verified_needs_another_persons_current_attestation() -> None:
    """Fails when the writer's own attestation, a service account's, or one bound to an
    earlier hash matches."""
    assert await _selected({"verified": True}) == ["runbook/deploy"]


async def test_updated_within_days_keeps_the_bound_and_drops_a_second_past_it() -> None:
    assert await _selected({"key_prefix": "age/", "updated_within_days": 30}) == [
        "age/at-the-bound"
    ]
    assert await _selected({"key_prefix": "age/", "updated_within_days": 31}) == [
        "age/at-the-bound",
        "age/past-the-bound",
    ]


async def test_agent_narrows_to_one_agents_rows() -> None:
    assert await _selected({"key_prefix": "runbook/", "agent": "planner"}) == ["runbook/rollback"]


async def test_every_condition_stated_must_hold() -> None:
    every = {
        "memory_type": "semantic",
        "key_prefix": "runbook/",
        "tags_all": ["runbook"],
        "tags_any": ["approved"],
        "pinned": True,
        "verified": True,
        "updated_within_days": 2,
        "agent": "writer",
    }
    assert await _selected(every) == ["runbook/deploy"]
    for field, other in (("memory_type", "procedural"), ("agent", "planner")):
        assert await _selected({**every, field: other}) == []


async def test_a_user_filed_row_is_left_out_a_session_filed_one_is_read_in_key_order() -> None:
    """A row filed under a user that meets every condition is not selected; a
    session-filed and a deleted row sit beside it, and only the deleted one is dropped."""
    assert await _selected({"tags_all": ["runbook"]}) == [
        "runbook/deploy",
        "runbook/of-a-session",
        "runbook/rollback",
    ]


async def test_the_read_stops_at_its_limit() -> None:
    parsed = CopyRuleConditions.model_validate({"key_prefix": "note/"})
    rows = await store.candidates(
        ORG, SOURCE, parsed, now=NOW, scope=WHOLE_NAMESPACE, limit=2, ch=LocalCH(*_SETUP)
    )
    assert [r.memory_key for r in rows] == ["note/ci-verified", "note/self-verified"]


_SERVED = {"readers": 3, "within_days": 30}


def test_served_to_alone_is_refused() -> None:
    """Fails when `served_to` counts as a selecting condition: a rule with it alone
    would select every memory of the source that was read."""
    with pytest.raises(ValidationError, match="conditions need one of"):
        CopyRuleConditions.model_validate({"served_to": _SERVED})
    with pytest.raises(ValidationError, match="conditions need one of"):
        CopyRuleConditions.model_validate({"served_to": _SERVED, "agent": "writer"})
    assert CopyRuleConditions.model_validate({"pinned": True, "served_to": _SERVED}).served_to


@pytest.mark.parametrize(
    "served",
    [
        {"readers": 0, "within_days": 30},
        {"readers": 21, "within_days": 30},
        {"readers": 3, "within_days": 0},
        {"readers": 3, "within_days": 91},
        {"readers": 3},
        {"within_days": 30},
        {"readers": 3, "within_days": 30, "consumer": "cli"},
    ],
)
def test_served_to_bounds_are_1_to_20_readers_and_1_to_90_days(served: dict[str, Any]) -> None:
    """Both numbers are required and bounded, and an unknown key inside `served_to` is
    refused, as one beside it is."""
    assert (MAX_SERVED_READERS, MAX_SERVED_DAYS) == (20, 90)
    for kept in ({"readers": 1, "within_days": 1}, {"readers": 20, "within_days": 90}):
        assert CopyRuleConditions.model_validate({"pinned": True, "served_to": kept}).served_to
    with pytest.raises(ValidationError):
        CopyRuleConditions.model_validate({"pinned": True, "served_to": served})


def test_a_rule_without_served_to_keeps_its_canonical_form() -> None:
    """Fails when a default of the condition is serialised: every rule stored without it
    would get a new text, hash and revision at its next save."""
    plain = CopyRuleConditions.model_validate({"tags_all": ["b", "a"], "pinned": True})
    assert canonical(plain) == '{"pinned":true,"tags_all":["a","b"]}'
    with_it = CopyRuleConditions.model_validate(
        {"pinned": True, "served_to": {"within_days": 30, "readers": 3}}
    )
    assert canonical(with_it) == '{"pinned":true,"served_to":{"readers":3,"within_days":30}}'
    assert stored_conditions(canonical(with_it)) == (
        {"pinned": True, "served_to": {"readers": 3, "within_days": 30}},
        True,
    )


async def test_the_python_form_ignores_served_to() -> None:
    """`matches` judges a row by its own columns: it answers the same with and without
    `served_to`, so the head check of a run never drops a row for its readers. The
    statement's twin is checked without the condition."""
    for conditions in ({"key_prefix": "runbook/"}, {"verified": True}, {"tags_any": ["oncall"]}):
        without = CopyRuleConditions.model_validate(conditions)
        with_it = CopyRuleConditions.model_validate({**conditions, "served_to": _SERVED})
        for row in _stored():
            assert matches(with_it, row, NOW) == matches(without, row, NOW), row.memory_key
        assert await _selected(conditions)


def _receipt(key: str, reader: str, **over: Any) -> str:
    """One `VALUES` tuple of `loom.read_receipts`: `reader` was served the current
    content of `key` a day ago."""
    f = {"ts": NOW - timedelta(days=1), "sha": H1, "user_id": "-", "ns": SOURCE, **over}
    return (
        f"('{f['ts']}', '{ORG}', '{f['ns']}', 'memory', '{key}', '{f['sha']}', "
        f"'memory.search', '{reader}', '{f['user_id']}')"
    )


_RECEIPTS = (
    # Three readers, one of them twice and one in another case.
    *(_receipt("runbook/deploy", who) for who in ("bob", "carol", "Carol", "dan", "dan")),
    # Two readers, and a third who read as the user `erin`.
    *(_receipt("runbook/rollback", who) for who in ("bob", "carol")),
    _receipt("runbook/rollback", "sa:agent", user_id="Erin"),
    # Three readers of which one read a second before the window opened, one read an
    # earlier content, and one read receipt recorded no hash.
    _receipt("runbook/of-a-session", "bob"),
    _receipt("runbook/of-a-session", "carol", ts=NOW - timedelta(days=30, seconds=1)),
    _receipt("runbook/of-a-session", "dan", sha=H2),
    _receipt("runbook/of-a-session", "erin", sha=""),
    # Three readers of the same key in another namespace.
    *(_receipt("note/standup", who, ns="elsewhere") for who in ("bob", "carol", "dan")),
)
_WITH_RECEIPTS = (
    *_SETUP,
    ddl("read_receipts"),
    "INSERT INTO loom.read_receipts (ts, org, namespace, kind, item_key, content_sha256, "
    "operation, actor, user_id) VALUES " + ", ".join(_RECEIPTS),
)


async def test_served_to_selects_the_content_enough_readers_were_served() -> None:
    """The statement's predicate over real receipts: distinct readers in lower case, a
    reader who read as a user counted as that user, and only receipts of the row's
    current hash, inside the window, in the source namespace. Fails when repeats count,
    when a receipt with another or no hash counts, and when the window is not applied."""

    async def selected(readers: int, days: int = 30, **stated: Any) -> list[str]:
        served = {"served_to": {"readers": readers, "within_days": days}}
        parsed = CopyRuleConditions.model_validate({**(stated or {"key_prefix": "r"}), **served})
        local = LocalCH(*_WITH_RECEIPTS)
        rows = await store.candidates(
            ORG, SOURCE, parsed, now=NOW, scope=WHOLE_NAMESPACE, limit=100, ch=local
        )
        return [r.memory_key for r in rows]

    assert await selected(3) == ["runbook/deploy", "runbook/rollback"]
    assert await selected(4) == []
    assert await selected(1) == ["runbook/deploy", "runbook/of-a-session", "runbook/rollback"]
    # A day more of window takes in the read made a second before it.
    assert await selected(2) == ["runbook/deploy", "runbook/rollback"]
    assert await selected(2, days=31) == [
        "runbook/deploy",
        "runbook/of-a-session",
        "runbook/rollback",
    ]
    # A rule that states no key prefix reads the receipts of the whole namespace, and
    # one that states a longer prefix those under it: each selects by the same counts.
    assert await selected(3, tags_any=["runbook"]) == ["runbook/deploy", "runbook/rollback"]
    assert await selected(1, key_prefix="runbook/r") == ["runbook/rollback"]


async def test_readers_by_key_names_the_readers_of_each_pair_asked_for() -> None:
    """Fails when the read is not scoped to the namespace, counts a receipt with no
    hash, or answers a key or an earlier content of a key that it was not asked for."""
    read = await receipt_reads.readers_by_key(
        ORG,
        SOURCE,
        [
            ("runbook/rollback", H1),
            ("runbook/of-a-session", H1),
            ("runbook/of-a-session", ""),
            ("note/standup", H1),
        ],
        since=NOW - timedelta(days=30),
        ch=LocalCH(*_WITH_RECEIPTS),
    )
    # `runbook/of-a-session` was also served at `H2`, which no pair names.
    assert read == {
        ("runbook/rollback", H1): frozenset({"bob", "carol", "erin"}),
        ("runbook/of-a-session", H1): frozenset({"bob"}),
    }
    assert await receipt_reads.readers_by_key(ORG, SOURCE, [], since=NOW, ch=None) == {}


def _read_by(actor: str, *readers: str) -> bool:
    """Whether a rule asking for two readers keeps a row `actor` wrote that `readers`
    were served."""
    two = CopyRuleConditions.model_validate(
        {"pinned": True, "served_to": {"readers": 2, "within_days": 7}}
    )
    return served_to_enough(two, SimpleNamespace(actor=actor), frozenset(readers))


def test_the_writer_is_left_out_by_subject_and_a_pipeline_has_no_writer() -> None:
    """Fails when the row's actor, which carries a kind, is compared with a reader as
    stored, and when a writer in another case than the reader counts as another."""
    assert _read_by("human:Alice", "alice", "bob") is False
    assert _read_by("human:alice", "alice", "bob", "carol") is True
    assert _read_by("process:ci", "ci", "bob") is False
    # A row no principal stands behind has no writer to leave out.
    assert _read_by("", "alice", "bob") is True
    without = CopyRuleConditions.model_validate({"pinned": True})
    assert served_to_enough(without, SimpleNamespace(actor="human:alice"), frozenset()) is True
