"""The kind state of a worklist page: one read of its requirement, hypothesis and experiment
items' rows (`reads.kind_heads`, bound to the request's scope), none for a page without
them, and a failed read leaves the field unset and the answer partial. The read takes every
row that holds its value, as the ranking lists a proposal or an expired row too; the
default read takes the served rows alone, under both authorities, at most a hundred a key,
the row of an identity named first among them."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import worklist
from server.memory.store import reads
from server.observability import degradations
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.kinds_rows import head, row

HYP = row("hypothesis")  # its id and key
REFUTED = ["kind-status:refuted", "kind-status-by:exp:ledger-run"]
USER = ReadFilters(scope="own_user", user_id="u1", session_id=None)
# The identity of the row past the bound of a key holding one row more than it.
LAST = ("a100", "-", "-")


def _item(memory_type: str, memory_id: str = HYP["memory_id"], key: str = HYP["memory_key"]):
    return SimpleNamespace(
        memory_type=memory_type, memory_key=key, memory_id=memory_id, kind_state=None
    )


async def test_a_page_without_kind_items_reads_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def kind_heads(*a: Any, **kw: Any) -> list[Any]:
        raise AssertionError("a page of no requirement, hypothesis or experiment reads none")

    monkeypatch.setattr(worklist, "kind_heads", kind_heads)
    items = [_item("semantic"), _item("decision")]
    await worklist.apply_kind_states("o", "n", items, WHOLE_NAMESPACE)
    assert [i.kind_state for i in items] == [None, None]


async def test_a_failed_read_leaves_kind_state_unset_and_the_answer_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def kind_heads(*a: Any, **kw: Any) -> list[Any]:
        raise RuntimeError("the memory table is away")

    monkeypatch.setattr(worklist, "kind_heads", kind_heads)
    items = [_item("hypothesis")]
    with degradations.scoped():
        await worklist.apply_kind_states("o", "n", items, WHOLE_NAMESPACE)
        noted = degradations.current()
    assert items[0].kind_state is None
    assert noted == ["namespace.worklist: kind_state_unread"]


async def test_an_item_the_scoped_read_did_not_return_keeps_no_kind_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[dict[str, Any]] = []

    async def kind_heads(org: str, namespace: str, keys: list[str], **kw: Any) -> list[Any]:
        asked.append({"keys": keys, **kw})
        return [head("hypothesis", REFUTED)]

    monkeypatch.setattr(worklist, "kind_heads", kind_heads)
    other = "22222222-2222-2222-2222-222222222222"
    items = [_item("hypothesis"), _item("experiment", other, "exp:ledger-run")]
    await worklist.apply_kind_states("o", "n", items, USER)
    first = items[0].kind_state
    assert first is not None and (first.kind, first.status) == ("hypothesis", "refuted")
    assert items[1].kind_state is None
    assert asked == [{"keys": ["exp:ledger-run", HYP["memory_key"]], "scope": USER, "held": True}]


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _hypothesis(
    agent: str,
    n: int,
    user_id: str = "u1",
    status: str = "active",
    on_expire: str = "",
    **ends: str,
) -> str:
    """An insert of a hypothesis row at HYP's key that its writer marked refuted, its
    `expires_at` and `valid_to` given as SQL."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, status, version, tags, memory_id, expires_at, on_expire, "
        f"valid_to) VALUES ('o', 'n', '{agent}', '{user_id}', '-', '{HYP['memory_key']}', "
        f"'hypothesis', 'v', '{status}', 1, {REFUTED!r}, '{_id(n)}', "
        f"{ends.get('expires_at', 'NULL')}, '{on_expire}', {ends.get('valid_to', 'NULL')})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_proposed_or_expired_hypothesis_item_carries_its_kind_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = LocalCH(
        ddl("memory"),
        _hypothesis("proposed", 1, status="proposed"),
        _hypothesis("expired", 2, expires_at="now() - 86400"),
        _hypothesis("ended", 3, valid_to="now() - 86400"),
        _hypothesis("live", 4),
        _hypothesis("duplicate", 5, status="duplicate"),
        _hypothesis("superseded", 6, status="superseded"),
        _hypothesis("other-user", 7, user_id="u2"),
        _hypothesis("demoted", 8, expires_at="now() - 86400", on_expire="demote"),
        _hypothesis("unexpired", 9, expires_at="now() + 86400", valid_to="now() + 86400"),
    )
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    items = [_item("hypothesis", _id(1)), _item("hypothesis", _id(2))]
    await worklist.apply_kind_states("o", "n", items, USER)
    assert [i.kind_state and i.kind_state.status for i in items] == ["refuted", "refuted"]

    # Every row in the scope that holds its value; a superseded row and u2's never.
    key = [HYP["memory_key"]]
    held = await reads.kind_heads("o", "n", key, scope=USER, held=True)
    assert [h.agent for h in held] == [
        "demoted",
        "duplicate",
        "ended",
        "expired",
        "live",
        "proposed",
        "unexpired",
    ]
    # The served rows alone, the same as the Postgres twin's.
    served = await reads.kind_heads("o", "n", key, scope=USER)
    assert [h.agent for h in served] == ["demoted", "live", "unexpired"]


async def test_the_postgres_heads_keep_the_served_rows_at_most_a_hundred_a_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = naive_utc_now()
    past, later = now - timedelta(days=1), now + timedelta(days=1)

    def pg_row(agent: str, key: str = HYP["memory_key"], **cols: Any) -> dict[str, Any]:
        return {
            **row("hypothesis", memory_key=key, agent=agent, memory_id=f"id-{agent}"),
            "actor": "",
            "created_at": past,
            "version": 1,
            "sensitivity": "",
            "value": "v",
            "status": "active",
            "expires_at": None,
            "on_expire": "",
            "valid_to": None,
            **cols,
        }

    heads = [
        pg_row("live"),
        pg_row("expired", expires_at=past),
        pg_row("demoted", expires_at=past, on_expire="demote"),
        pg_row("superseded", status="superseded"),
        pg_row("ended", valid_to=past),
        pg_row("proposed", status="proposed"),
        pg_row("unexpired", expires_at=later, valid_to=later),
    ]
    many = [pg_row(f"a{i:03d}", "exp:many") for i in range(reads.KIND_HEADS_PER_KEY + 1)]

    async def live_key_heads(org: str, namespace: str, keys: list[str], **kw: Any):
        return [h for h in [*heads, *many] if h["memory_key"] in keys]

    monkeypatch.setattr(reads.pg, "enabled", lambda: True)
    monkeypatch.setattr(reads.pg_memory, "live_key_heads", live_key_heads)
    key = [HYP["memory_key"]]
    served = await reads.kind_heads("o", "n", key, scope=WHOLE_NAMESPACE)
    assert [h.agent for h in served] == ["demoted", "live", "unexpired"]
    held = await reads.kind_heads("o", "n", key, scope=WHOLE_NAMESPACE, held=True)
    assert [h.agent for h in held] == [
        "demoted",
        "ended",
        "expired",
        "live",
        "proposed",
        "unexpired",
    ]
    capped = await reads.kind_heads("o", "n", ["exp:many", *key], scope=WHOLE_NAMESPACE)
    by_key = [h.memory_key for h in capped]
    assert by_key.count("exp:many") == reads.KIND_HEADS_PER_KEY
    assert by_key.count(HYP["memory_key"]) == 3
    # The row of the identity named first leads its key, past the cut.
    led = await reads.kind_heads("o", "n", ["exp:many"], scope=WHOLE_NAMESPACE, first=LAST)
    assert [h.agent for h in led] == ["a100", *(f"a{i:03d}" for i in range(99))]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_row_of_the_identity_named_first_is_read_past_a_keys_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, status, version, memory_id) "
        "SELECT 'o', 'n', concat('a', leftPad(toString(number), 3, '0')), '-', '-', "
        "'exp:many', 'experiment', 'v', 'active', 1, generateUUIDv4() "
        f"FROM numbers({reads.KIND_HEADS_PER_KEY + 1})",
    )
    monkeypatch.setattr(reads, "_default_client", lambda: ch)
    capped = await reads.kind_heads("o", "n", ["exp:many"], scope=WHOLE_NAMESPACE)
    assert [h.agent for h in capped] == [f"a{i:03d}" for i in range(100)]
    led = await reads.kind_heads("o", "n", ["exp:many"], scope=WHOLE_NAMESPACE, first=LAST)
    assert [h.agent for h in led] == ["a100", *(f"a{i:03d}" for i in range(99))]
